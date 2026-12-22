# SPDX-License-Identifier: GPL-2.0-or-later
"""Rules that recognize spam and phishing by the message headers alone.

The rules are deliberately few and simple. ``certain`` decides whether a message
may be moved on the server, so a rule only belongs there if honest senders
practically never match it.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from email import policy
from email.message import Message
from email.parser import BytesHeaderParser
from email.utils import parseaddr

from mailabruf.config import Account
from mailabruf.mailinfo import header_text

# Increase after changing a rule: archived messages are then assessed again.
_RULES_VERSION = 1

HEADER_FIELDS = ("From", "Authentication-Results", "X-GEM-Spam-Flag", "X-RZG-Expurgate")

_FREEMAIL = frozenset(
    "aol.com freenet.de gmail.com gmx.de gmx.net googlemail.com hotmail.com hotmail.de "
    "icloud.com outlook.com outlook.de web.de yahoo.com yahoo.de".split()
)
# Only names that are not also common words, first names or surnames ("Hermes", "Elster", "Ing.").
_BRAND = re.compile(
    r"\b(adac|amazon|commerzbank|dhl|dkb|doctolib|dpd|easybank|ebay|hetzner|hypovereinsbank|"
    r"klarna|mastercard|metamask|microsoft|netflix|paypal|postbank|sparkasse|strato|telekom|"
    r"vodafone|volksbank)\b"
)
_INVISIBLE = "\u200b\u200c\u200d\u2060\ufeff"
_HIDDEN_IN_WORD = re.compile(rf"\w[{_INVISIBLE}]+\w")
_LONG_NUMBER = re.compile(r"\d{6,}")


@dataclass(frozen=True)
class Verdict:
    reasons: tuple[str, ...] = ()
    certain: bool = False

    @property
    def text(self) -> str:
        return "; ".join(self.reasons)


def fingerprint(account: Account) -> str:
    """Changes whenever stored verdicts of the account are outdated."""
    parts = [str(_RULES_VERSION), account.host, *sorted(s.lower() for s in account.trusted_senders)]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


def assess(header: bytes, account: Account) -> Verdict:
    message = BytesHeaderParser(policy=policy.default).parsebytes(header)
    name, address = sender(message)
    if is_trusted(address, account.trusted_senders):
        return Verdict()
    domain = _registered_domain(address)

    certain = []
    if header_text(message, "X-GEM-Spam-Flag").upper() == "YES" or header_text(
        message, "X-RZG-Expurgate"
    ).lower().startswith("dangerous"):
        certain.append("marked as spam or dangerous by the provider")
    if _is_disguised(name):
        certain.append("disguised sender name")
    if _LONG_NUMBER.search(domain):
        certain.append("long number in the sender domain")
    if domain in _FREEMAIL and _BRAND.search(name.casefold()):
        certain.append("company name with a freemail address")

    reasons = list(certain)
    if _is_unauthenticated(message, account.host):
        reasons.append("sender not authenticated (SPF, DKIM, DMARC)")
    return Verdict(tuple(reasons), bool(certain))


def sender(message: Message) -> tuple[str, str]:
    """Display name and lower-case address of the first sender."""
    name, address = parseaddr(header_text(message, "From"))
    return name, address.lower()


def is_trusted(address: str, trusted: tuple[str, ...]) -> bool:
    """Entries are complete addresses or, starting with "@", whole domains."""
    return any(
        address.endswith(entry.lower()) if entry.startswith("@") else address == entry.lower()
        for entry in trusted
    )


def _registered_domain(address: str) -> str:
    return ".".join(address.rpartition("@")[2].split(".")[-2:])


def _is_disguised(name: str) -> bool:
    """Latin words with look-alike letters of other scripts or invisible characters."""
    if not any("LATIN" in unicodedata.name(c, "") for c in name):
        return False
    if _HIDDEN_IN_WORD.search(name):
        return True
    for word in re.findall(r"\w+", name):
        scripts = {unicodedata.name(c, "?").split()[0] for c in word if c.isalpha()}
        if "LATIN" in scripts and scripts & {"CYRILLIC", "GREEK"}:
            return True
    return False


def _is_unauthenticated(message: Message, host: str) -> bool:
    """SPF, DKIM and DMARC were checked by the provider and none of them passed."""
    results = _authentication_results(message, host)
    return (
        results.get("spf") in ("none", "fail", "softfail", "permerror")
        and results.get("dkim") in ("none", "fail")
        and results.get("dmarc") != "pass"
    )


def _authentication_results(message: Message, host: str) -> dict[str, str]:
    """Results of the topmost header written by the mail provider itself.

    Senders can add such headers, too; those are further down or carry another name.
    """
    for value in message.get_all("Authentication-Results", []):
        # Quoted strings contain text chosen by the sender.
        server, *parts = re.sub(r'"[^"]*"', "", str(value)).split(";")
        if _provider(server.strip()) != _provider(host):
            continue
        results: dict[str, str] = {}
        for part in parts:
            if match := re.match(r"\s*(spf|dkim|dmarc)=(\w+)", part, re.IGNORECASE):
                method, result = match[1].lower(), match[2].lower()
                if results.get(method) != "pass":
                    results[method] = result
        return results
    return {}


def _provider(host: str) -> str:
    """"strato" for both "imap.strato.de" and "strato.com"."""
    labels = host.lower().split(".")
    return labels[-2] if len(labels) > 1 else host.lower()
