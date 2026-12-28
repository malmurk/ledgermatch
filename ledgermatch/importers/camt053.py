"""Bank statements as ISO 20022 camt.053 XML.

defusedxml reads the file: it refuses document type declarations and entities, so a small
file cannot grow to gigabytes and cannot make us open other files or addresses.
Tags are looked up without their namespace, because every version of camt.053 has its own.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from xml.etree.ElementTree import Element, ParseError
from xml.parsers.expat import errors

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from ledgermatch.domain.errors import ImportRefused, InvalidRequest
from ledgermatch.domain.money import Money, total
from ledgermatch.domain.month_end import check_day
from ledgermatch.domain.statement import Statement, StatementLine
from ledgermatch.domain.text import LONGEST_NAME, LONGEST_TEXT, clean_text

_MOST_STATEMENTS = 50


def read_camt053(data: bytes, *, max_rows: int) -> list[Statement]:
    """Read every statement in the file. Only booked entries count, pending ones are left out."""
    try:
        root = ElementTree.fromstring(data, forbid_dtd=True)
    except DefusedXmlException:
        raise ImportRefused("The XML holds a document type or entities, which is unsafe") from None
    except ParseError as error:
        if error.code == errors.codes[errors.XML_ERROR_NO_MEMORY]:
            raise MemoryError from None  # some versions of expat report it as bad XML
        raise ImportRefused(f"The file is not valid XML: {error}") from None
    statements = root.findall("{*}BkToCstmrStmt/{*}Stmt")
    if not statements:
        raise ImportRefused("The file holds no camt.053 statement")
    if len(statements) > _MOST_STATEMENTS:
        raise ImportRefused(f"The file has more than {_MOST_STATEMENTS} statements. Split it")
    for tag in ("Ntry", "TxDtls"):  # a batch is one entry with many payments
        if len(root.findall(f".//{{*}}{tag}")) > max_rows:
            raise ImportRefused(f"The file has more than {max_rows:,} entries")
    try:
        return [_read_statement(statement) for statement in statements]
    except (ValueError, InvalidOperation, InvalidRequest) as error:
        raise ImportRefused(f"The statement could not be read: {error}") from None


def _text(element: Element, *paths: str) -> str:
    """The text of the first path that exists. Example: _text(entry, "BookgDt/Dt")."""
    for path in paths:
        found = element.find("/".join("{*}" + tag for tag in path.split("/")))
        if found is not None and found.text and found.text.strip():
            return " ".join(found.text.split())
    return ""


def _signed_amount(element: Element) -> Money:
    """Amount with currency. DBIT is money out, also for the entry that reverses another."""
    found = element.find("{*}Amt")
    if found is None:
        raise ValueError("an entry has no amount")
    amount = Money(Decimal((found.text or "").strip()), found.get("Ccy", ""))
    direction = _text(element, "CdtDbtInd")
    if direction not in ("CRDT", "DBIT"):
        raise ValueError("an entry does not say credit or debit")
    return amount if direction == "CRDT" else -amount


def _day(element: Element, tag: str) -> date:
    return check_day(date.fromisoformat(_text(element, f"{tag}/Dt", f"{tag}/DtTm")[:10]))


def _balance(statement: Element, *codes: str) -> tuple[Money, date]:
    """The balance with one of the codes, in order of preference (OPBD opening, CLBD closing)."""
    for code in codes:
        for balance in statement.findall("{*}Bal"):
            if _text(balance, "Tp/CdOrPrtry/Cd") == code:
                return _signed_amount(balance), _day(balance, "Dt")
    raise ValueError(f"the balance {codes[0]} is missing")


def _read_statement(statement: Element) -> Statement:
    # PRCD is the closing balance of the statement before, so it is the opening one here.
    opening, _ = _balance(statement, "OPBD", "PRCD")
    closing, closing_day = _balance(statement, "CLBD")
    lines: list[StatementLine] = []
    for entry in statement.findall("{*}Ntry"):
        if _text(entry, "Sts/Cd", "Sts") == "BOOK":
            lines += _read_entry(entry)
    days = [line.booked_on for line in lines]
    from_day = _text(statement, "FrToDt/FrDtTm")[:10]
    first_day = (
        check_day(date.fromisoformat(from_day)) if from_day else min(days, default=closing_day)
    )
    return Statement(
        account=clean_text(_text(statement, "Acct/Id/IBAN", "Acct/Id/Othr/Id"), LONGEST_NAME),
        first_day=min([first_day, *days]),
        last_day=max([closing_day, *days]),
        opening=opening,
        closing=closing,
        lines=tuple(lines),
    )


def _read_entry(entry: Element) -> list[StatementLine]:
    """One line per entry, or one per payment if the bank booked a batch and lists its parts."""
    amount = _signed_amount(entry)
    booked_on = _day(entry, "BookgDt")
    bank_id = clean_text(_text(entry, "AcctSvcrRef"), LONGEST_NAME)
    fallback_text = clean_text(_text(entry, "AddtlNtryInf"), LONGEST_TEXT)
    details = entry.findall("{*}NtryDtls/{*}TxDtls")
    parts = [_part_amount(detail, amount) for detail in details]
    known = [part for part in parts if part is not None]
    if len(details) > 1 and len(known) == len(details) and total(known, amount.currency) == amount:
        return [
            StatementLine(
                booked_on, part, _payer(detail, part), _remittance(detail) or fallback_text, bank_id
            )
            for detail, part in zip(details, known, strict=True)
        ]
    detail = details[0] if len(details) == 1 else entry
    text = " ".join(filter(None, (_remittance(d) for d in details))) or fallback_text
    return [StatementLine(booked_on, amount, _payer(detail, amount), text, bank_id)]


def _part_amount(detail: Element, whole: Money) -> Money | None:
    """The amount of one payment inside a batch, with the direction of the batch."""
    found = detail.find("{*}Amt")
    if found is None:
        found = detail.find("{*}AmtDtls/{*}TxAmt/{*}Amt")
    if found is None or found.get("Ccy") != whole.currency:
        return None
    part = Money(Decimal((found.text or "").strip()), whole.currency)
    return -part if whole.amount < 0 else part


def _payer(detail: Element, amount: Money) -> str:
    """The other side: the debtor if money came in, the creditor if it went out."""
    party = "Dbtr" if amount.amount >= 0 else "Cdtr"
    name = _text(detail, f"RltdPties/{party}/Nm", f"RltdPties/{party}/Pty/Nm")
    return clean_text(name, LONGEST_NAME)


def _remittance(detail: Element) -> str:
    """The payment text: free text, a structured reference, then the sender's own reference."""
    free = [" ".join((e.text or "").split()) for e in detail.findall("{*}RmtInf/{*}Ustrd")]
    structured = _text(detail, "RmtInf/Strd/CdtrRefInf/Ref")
    end_to_end = _text(detail, "Refs/EndToEndId")
    if end_to_end == "NOTPROVIDED":
        end_to_end = ""
    return clean_text(" ".join(filter(None, [*free, structured, end_to_end])), LONGEST_TEXT)
