from __future__ import annotations

import re
from datetime import date
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup, Tag

from .base import (
    AuthenticationError,
    FeeItem,
    LibraryBackend,
    LibraryType,
    LoanItem,
    ParseError,
)


# ISBN-13s are the only EANs in the Bookland prefixes.
_ISBN13_PATTERN = re.compile(r"^97[89]\d{10}$")


class RemseckBackend(LibraryBackend):
    """Backend for Mediathek Remseck (Koha/LMSCloud OPAC)."""

    library_type = LibraryType.REMSECK
    BASE_URL = "https://mt-remseck.lmscloud.net"
    #: Signs of a logged-in session, in the masthead that every OPAC page
    #: shares. Any one of them is enough: which are present varies by Koha
    #: version, and #useraccount in particular wraps only some of the tabs --
    #: on a current install it is on the fees page but not on the checkouts
    #: page, so relying on it alone made a working session look expired.
    ACCOUNT_MARKERS = ("#logout", ".loggedinusername", "#loggedinuser-menu", "#useraccount")
    #: Koha renders this graphic when it has no jacket for a record.
    NO_COVER_MARKER = "no-image"
    supports_details = True

    #: Koha/LMSCloud has no firewall of note, but a poll with detail pages is
    #: a dozen quick requests; a light pause keeps it a polite crawl.
    REQUEST_MIN_INTERVAL = 0.2

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        base_url: str | None = None,
    ) -> None:
        super().__init__(client, base_url=base_url)
        self._borrowernumber: str | None = None
        #: Hidden fields of form#renewselected (csrf_token, borrowernumber, from).
        self._renew_defaults: dict[str, str] = {}
        #: Renewal id -> the form field name that row's own control posts it as.
        self._renew_field_by_id: dict[str, str] = {}
        #: Field name the page's own renewal form posts ids as; the fallback
        #: for ids no row was seen for.
        self._renew_default_field = "issue"
        #: True when the page's renewal form carries a csrf token, i.e. the
        #: install is Koha 25.11+ and td.renew[data-order] is a real gate.
        self._renew_gate_active = False

    async def login(self, username: str, password: str) -> None:
        # Koha 25.11 validates a CSRF token on every OPAC POST, so the login
        # must begin with a GET and replay the fields the served form carries.
        resp = await self._get(f"{self.base_url}/cgi-bin/koha/opac-user.pl")
        data = self._login_fields(BeautifulSoup(resp.text, "lxml"), username, password)
        resp = await self._post(f"{self.base_url}/cgi-bin/koha/opac-user.pl", data=data)

        soup = BeautifulSoup(resp.text, "lxml")
        # If the login form is still present, authentication failed. Match by
        # id, not name: the logged-in page carries a login modal
        # <form name="auth" id="modalAuth"> that must not read as logged out.
        if soup.find("form", id="auth"):
            raise AuthenticationError("Login failed: invalid credentials")
        # Harvest the renewal form from this same response so a
        # login -> renew sequence costs no extra GET.
        self._harvest_renew_form(soup)

    @staticmethod
    def _login_fields(soup: BeautifulSoup, username: str, password: str) -> dict[str, str]:
        """Build the login POST from the page's own auth form.

        Koha renames its login fields between versions (userid/password in
        22.11, login_userid/login_password plus login_op and csrf_token in
        25.11), so send every field the form declares and fill the two
        credential inputs by name pattern instead of hard-coding either dialect.
        """
        form = soup.find("form", id="auth")
        if isinstance(form, Tag):
            userid_input = form.find("input", attrs={"name": re.compile("userid")})
            password_input = form.find("input", attrs={"name": re.compile("password"), "type": "password"})
            if isinstance(userid_input, Tag) and isinstance(password_input, Tag):
                skip = {userid_input, password_input}
                data: dict[str, str] = {}
                for inp in form.find_all("input"):
                    if not isinstance(inp, Tag) or inp in skip:
                        continue
                    if (inp.get("type") or "text").lower() in ("submit", "button", "image", "reset"):
                        continue
                    name, value = inp.get("name"), inp.get("value")
                    if isinstance(name, str):
                        data[name] = value if isinstance(value, str) else ""
                data[_attr(userid_input, "name") or "login_userid"] = username
                data[_attr(password_input, "name") or "login_password"] = password
                return data
        # No auth form (already-authenticated GET, or a minimal test server):
        # post the current dialect; 22.11 has no meta token and accepts it bare.
        data = {
            "login_userid": username,
            "login_password": password,
            "koha_login_context": "opac",
            "login_op": "cud-login",
        }
        token = _attr(soup.select_one('meta[name="csrf-token"]'), "content")
        if token:
            data["csrf_token"] = token
        return data

    async def get_loans(self) -> list[LoanItem]:
        resp = await self._get(f"{self.base_url}/cgi-bin/koha/opac-user.pl")

        soup = BeautifulSoup(resp.text, "lxml")
        self._renew_gate_active = False
        self._harvest_renew_form(soup)
        self._require_logged_in(soup)

        table = soup.find("table", id="checkoutst")
        if not table or not isinstance(table, Tag):
            # Account page without a checkout table: nothing is borrowed.
            return []

        self._renew_field_by_id.clear()
        return [self._parse_loan_row(row) for row in table.select("tbody tr")]

    async def get_fees(self) -> list[FeeItem]:
        resp = await self._get(f"{self.base_url}/cgi-bin/koha/opac-account.pl")

        soup = BeautifulSoup(resp.text, "lxml")
        self._require_logged_in(soup)

        table = soup.find("table", id="finestable")
        if not table or not isinstance(table, Tag):
            # Account page without a fees table: no outstanding fees.
            return []

        fees: list[FeeItem] = []
        for row in table.select("tbody tr"):
            fees.append(self._parse_fee_row(row))
        return fees

    def _require_logged_in(self, soup: BeautifulSoup) -> None:
        """Fail loudly when the page is not a logged-in account page.

        Returning an empty list here would be indistinguishable from an
        account with nothing on it, which is how a scraper silently erases a
        borrowing history.
        """
        if any(soup.select_one(marker) for marker in self.ACCOUNT_MARKERS):
            return
        raise ParseError("Not a logged-in account page; the session may have expired")

    def _harvest_renew_form(self, soup: BeautifulSoup) -> None:
        """Remember the hidden fields of form#renewselected.

        Koha 25.11 requires the same csrf_token on opac-renew.pl as the page
        that rendered the checkboxes; borrowernumber and from ride along so
        the renewal posts exactly what the form would submit itself.
        """
        form = soup.find("form", id="renewselected")
        if not isinstance(form, Tag):
            return
        defaults: dict[str, str] = {}
        for inp in form.find_all("input"):
            if not isinstance(inp, Tag) or (inp.get("type") or "").lower() != "hidden":
                continue
            name, value = inp.get("name"), inp.get("value")
            if isinstance(name, str):
                defaults[name] = value if isinstance(value, str) else ""
        if not defaults:
            return
        # td.renew[data-order] is only a renewability verdict on installs that
        # post a csrf token (Koha 25.11+); on 22.11 the attribute is DataTables
        # sort text, and gating on it marked rows renewable-looking-blocked.
        self._renew_gate_active = "csrf_token" in defaults
        # The renewal form's own checkbox name is the dialect: 25.11 renews by
        # issue, 22.11 by item. renew_loan falls back to it for ids it never
        # saw a row for, so a login -> renew flow needs no prior get_loans().
        names = {
            inp.get("name") for inp in form.find_all("input", attrs={"type": lambda t: (t or "").lower() != "hidden"})
        }
        if "issue" in names:
            self._renew_default_field = "issue"
        elif "item" in names:
            self._renew_default_field = "item"
        self._renew_defaults = defaults
        if "borrowernumber" in defaults:
            self._borrowernumber = defaults["borrowernumber"]

    async def renew_loan(self, item_id: str) -> bool:
        if not self._renew_defaults:
            await self.get_loans()  # fetch the renewal form: csrf token + borrowernumber
        # Post back the field name the row's own control uses: 25.11 renews by
        # issue=<issue_id>, 22.11 by item=<itemnumber>. op=cud-renew is
        # mandatory on 25.11 and ignored by 22.11.
        field = self._renew_field_by_id.get(item_id, self._renew_default_field)
        data = {**self._renew_defaults, "op": "cud-renew", field: item_id}
        resp = await self._post(f"{self.base_url}/cgi-bin/koha/opac-renew.pl", check=False, data=data)
        if resp.status_code != 200:
            return False
        # The server redirects to opac-user.pl with renewed=... on success.
        # 25.11 echoes itemnumbers there while we post issue ids, and exactly
        # one issue is posted per call, so a non-empty renewed= is the only
        # reliable success signal.
        return bool(resp.url.params.get("renewed", "").strip())

    async def renew_all(self, days_remaining_threshold: int = 14) -> int:
        loans = await self.get_loans()
        renewed = 0
        for loan in loans:
            if loan.can_be_renewed and loan.days_remaining <= days_remaining_threshold:
                if await self.renew_loan(loan.item_id):
                    renewed += 1
        return renewed

    async def fetch_details(self, loan: LoanItem) -> LoanItem:
        """Fill in ISBN and a better cover from the catalogue detail page."""
        if not loan.detail_url:
            return loan

        resp = await self._get(loan.detail_url)
        soup = BeautifulSoup(resp.text, "lxml")

        isbn = _first_text(soup, 'span[property="isbn"]')
        if isbn is None:
            # Non-book media carry a product GTIN here, not a book number.
            ean = _first_text(soup, 'span[property="ean"]')
            if ean and _ISBN13_PATTERN.match(ean):
                isbn = ean
        if isbn:
            loan.isbn = isbn

        cover = self._absolute(_attr(soup.select_one("div.bookcover div.cover-image img"), "src"))
        if cover and self.NO_COVER_MARKER not in cover:
            loan.cover_url = cover

        return loan

    def _absolute(self, url: str | None) -> str | None:
        """Resolve an OPAC-relative URL against the configured base URL."""
        if not url:
            return None
        return urljoin(f"{self.base_url}/", url)

    def _parse_loan_row(self, row: Tag) -> LoanItem:
        title_tag = row.select_one("td.title a.title")
        title = _title_text(title_tag)

        author = _cell_text(row, "td.author")
        item_id, renew_field = _extract_renew_target(row)
        if item_id:
            self._renew_field_by_id[item_id] = renew_field
        else:
            item_id = _extract_biblionumber(title_tag)
        media_type = _cell_text(row, "td.itype")
        call_number = _cell_text(row, "td.call_no")
        # 25.11 renamed td.branch to td.branchcode; the fallback keeps old installs working.
        library_branch = _cell_text(row, "td.branch") or _cell_text(row, "td.branchcode")

        due_date = _parse_data_order_date(row, "td.date_due")
        checkout_date = _parse_data_order_date(row, "td.checkout_date")

        detail_url = self._absolute(_attr(title_tag, "href"))
        cover_url = self._absolute(_attr(row.select_one("td.jacketcell img"), "src"))
        if cover_url and self.NO_COVER_MARKER in cover_url:
            cover_url = None

        times_renewed, max_renewals = _parse_renewals(row)
        no_renewal_before = _parse_no_renewal_before(row)
        renewals_disabled = _is_renewals_disabled(row)

        # On the csrf dialect td.renew[data-order] is what the server itself
        # would honour: a positive number means it would renew this row now.
        # The countdown text survives on rows it renders as blocked by
        # holds/fines. On older installs the attribute is sort text, so there
        # the text heuristic below is the only signal.
        server_gate = _renew_gate(row) if self._renew_gate_active else None
        window_open = no_renewal_before is None or date.today() >= no_renewal_before
        if server_gate is None:
            can_be_renewed = times_renewed < max_renewals and not renewals_disabled and window_open
        else:
            can_be_renewed = server_gate > 0 and window_open

        return LoanItem(
            title=title,
            item_id=item_id,
            due_date=due_date or date.today(),
            checkout_date=checkout_date,
            author=author or None,
            media_type=media_type or None,
            library_branch=library_branch or None,
            call_number=call_number or None,
            can_be_renewed=can_be_renewed,
            times_renewed=times_renewed,
            max_renewals=max_renewals,
            cover_url=cover_url,
            detail_url=detail_url,
        )

    @staticmethod
    def _parse_fee_row(row: Tag) -> FeeItem:
        cells = row.find_all("td")
        if len(cells) < 6:
            return FeeItem(description="", amount=0.0)

        created_str = cells[0].get_text(strip=True)
        description = cells[3].get_text(strip=True)
        amount_str = cells[5].get_text(strip=True)

        return FeeItem(
            description=description,
            amount=_parse_german_decimal(amount_str),
            date=_parse_german_date(created_str),
        )


def _extract_renew_target(row: Tag) -> tuple[str, str]:
    """Extract the id the renew control posts, and the field name it posts it as.

    Koha 25.11 renews by issue id: <input name="issue" value="678885"> plus an
    <a class="submit-form-link" data-issue="678885" data-op="cud-renew">.
    Koha <= 23.x renews by itemnumber: <input name="item" value="678885"> or
    <a href="...opac-renew.pl?...item=678885...">.
    """
    for selector, field in (
        ('td.renew input[name="issue"]', "issue"),
        ('td.renew input[name="item"]', "item"),
        ("td.renew a.submit-form-link[data-issue]", "issue"),
    ):
        control = row.select_one(selector)
        if isinstance(control, Tag):
            val = control.get("value") or control.get("data-issue")
            if isinstance(val, str) and val:
                return val, field
    # Legacy fallback: extract from renewal link
    link = row.select_one("td.renew a[href*='opac-renew.pl']")
    if link and isinstance(link, Tag):
        href = link.get("href", "")
        if isinstance(href, str):
            m = re.search(r"item=(\d+)", href)
            if m:
                return m.group(1), "item"
    return "", "issue"


def _renew_gate(row: Tag) -> int | None:
    """The server's own renewability verdict: td.renew[data-order].

    Live Koha puts the number of renewals it would grant right now there --
    0 for a row blocked by a hold, a fine, or the renewal window, even while
    the countdown text still reads as renewable.
    """
    cell = row.select_one("td.renew")
    if not isinstance(cell, Tag):
        return None
    value = cell.get("data-order")
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _extract_biblionumber(title_tag: Tag | None) -> str:
    """Extract biblionumber from the title link href (e.g. biblionumber=12345)."""
    if not title_tag:
        return ""
    href = title_tag.get("href", "")
    if isinstance(href, str):
        m = re.search(r"biblionumber=(\d+)", href)
        if m:
            return m.group(1)
    return ""


def _title_text(title_tag: Tag | None) -> str:
    """Read the title out of the loan row's catalogue link.

    Koha puts the title and its subtitle in sibling spans with no separator
    between them, so taking the link's text whole runs the two together:
    "So geht Technik!" and "Warum Toaster toasten" arrive as one word. Join
    them the way Koha's own detail page does, and fall back to the plain text
    for installations that render no spans at all.
    """
    if title_tag is None:
        return ""
    parts = [
        span.get_text(strip=True)
        for span in title_tag.select("span.biblio-title, span.subtitle, span.part_name, span.part_number")
    ]
    parts = [part for part in parts if part]
    if parts:
        return " : ".join(parts)
    return title_tag.get_text(strip=True)


def _attr(tag: Tag | None, name: str) -> str | None:
    if tag is None:
        return None
    value = tag.get(name)
    return value if isinstance(value, str) else None


def _first_text(soup: BeautifulSoup, selector: str) -> str | None:
    tag = soup.select_one(selector)
    if tag is None:
        return None
    text = tag.get_text(strip=True)
    return text or None


def _cell_text(row: Tag, selector: str) -> str:
    cell = row.select_one(selector)
    if not cell:
        return ""
    # Remove tdlabel spans before extracting text (Koha adds hidden labels)
    for label in cell.select("span.tdlabel"):
        label.decompose()
    return cell.get_text(strip=True)


def _parse_data_order_date(row: Tag, selector: str) -> date | None:
    cell = row.select_one(selector)
    if not cell:
        return None
    data_order = cell.get("data-order")
    if data_order and isinstance(data_order, str):
        try:
            # data-order may contain datetime "2026-04-25 23:59:00"; take date part only
            date_str = data_order.split()[0]
            return date.fromisoformat(date_str)
        except (ValueError, IndexError):
            pass
    # Fallback: parse German date from text
    return _parse_german_date(cell.get_text(strip=True))


def _parse_german_date(text: str) -> date | None:
    """Parse DD.MM.YYYY format."""
    m = re.match(r"(\d{2})\.(\d{2})\.(\d{4})", text)
    if m:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    return None


def _parse_german_decimal(text: str) -> float:
    """Parse German decimal format (comma as separator)."""
    cleaned = text.replace(".", "").replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def _parse_renewals(row: Tag) -> tuple[int, int]:
    """Extract (times_renewed, max_renewals) from renewal cell.

    Real format: "( X von Y Verlängerungen verbleiben )" where X = remaining, Y = total.
    """
    renew_cell = row.select_one("td.renew")
    if not renew_cell:
        return 0, 0
    text = renew_cell.get_text()
    m = re.search(r"(\d+)\s+von\s+(\d+)\s+Verlängerungen\s+verbleiben", text)
    if m:
        remaining = int(m.group(1))
        total = int(m.group(2))
        return total - remaining, total
    # Legacy fallback: "Verlängerungen: X von Y" or "X von Y"
    m = re.search(r"(\d+)\s+von\s+(\d+)", text)
    if m:
        return int(m.group(1)), int(m.group(2))
    return 0, 0


def _parse_no_renewal_before(row: Tag) -> date | None:
    """Extract the earliest renewal date from 'Keine Verlängerung vor DD.MM.YYYY HH:MM'."""
    span = row.select_one("span.no-renewal-before")
    if not span:
        return None
    text = span.get_text(strip=True)
    m = re.search(r"(\d{2})\.(\d{2})\.(\d{4})", text)
    if m:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    return None


def _is_renewals_disabled(row: Tag) -> bool:
    """Check if renewals are explicitly disabled via 'Keine Verlängerung möglich'."""
    span = row.select_one("span.renewals-disabled")
    return span is not None
