"""
synth/personas.py
-----------------
Phase-1 persona catalogue and fictional Indian MSME identity generators (M16 §2–§3, D-029).
Zero real bank names, zero real PAN/GSTIN/IFSC values.
"""

import random
from dataclasses import dataclass
from enum import StrEnum


class Persona(StrEnum):
    CLEAN = "CLEAN"
    OWNER_CAPITAL_INFLATION = "OWNER_CAPITAL_INFLATION"
    HIDDEN_EMI = "HIDDEN_EMI"
    ROUND_TRIPPING = "ROUND_TRIPPING"
    FREQUENT_BOUNCES = "FREQUENT_BOUNCES"
    CASH_HEAVY = "CASH_HEAVY"
    MISSING_DOCUMENT = "MISSING_DOCUMENT"
    THIN_HISTORY = "THIN_HISTORY"
    NAME_MISMATCH = "NAME_MISMATCH"


PHASE1_PERSONAS: tuple[Persona, ...] = tuple(Persona)

PERSONA_EXPECTED_FINDINGS: dict[Persona, list[str]] = {
    Persona.CLEAN: [],
    Persona.OWNER_CAPITAL_INFLATION: [
        "FND_REC_DECLARED_REVENUE_MISMATCH",
        "FND_BANK_HIGH_NON_OPERATING_CREDITS",
        "FND_BANK_OWNER_CAPITAL_AS_INFLOW",
    ],
    Persona.HIDDEN_EMI: ["FND_REC_UNDISCLOSED_EMI"],
    Persona.ROUND_TRIPPING: [
        "FND_BANK_ROUND_TRIPPING",
        "FND_REC_DECLARED_REVENUE_MISMATCH",
    ],
    Persona.FREQUENT_BOUNCES: ["FND_BANK_BOUNCES"],
    Persona.CASH_HEAVY: ["FND_BANK_HIGH_CASH_DEPOSITS"],
    Persona.MISSING_DOCUMENT: ["FND_DOC_MISSING_REQUIRED"],
    Persona.THIN_HISTORY: ["FND_BANK_INSUFFICIENT_HISTORY"],
    Persona.NAME_MISMATCH: ["FND_ID_NAME_MISMATCH"],
}


@dataclass(frozen=True, slots=True)
class SyntheticBank:
    layout_id: str
    bank_name: str
    ifsc_code: str
    branch_name: str
    held_out: bool


SYNTHETIC_BANKS: dict[str, SyntheticBank] = {
    "L1": SyntheticBank(
        layout_id="L1",
        bank_name="Northwind Co-operative Bank",
        ifsc_code="SYNB0001042",
        branch_name="MIDC Industrial Branch, Pune",
        held_out=False,
    ),
    "L2": SyntheticBank(
        layout_id="L2",
        bank_name="Deccan Mercantile Bank",
        ifsc_code="SYNB0002087",
        branch_name="Nariman Commercial Branch, Mumbai",
        held_out=False,
    ),
    "L3": SyntheticBank(
        layout_id="L3",
        bank_name="Vindhya Sahakari Bank",
        ifsc_code="SYNB0003115",
        branch_name="Peenya Phase II Branch, Bengaluru",
        held_out=False,
    ),
    "L4": SyntheticBank(
        layout_id="L4",
        bank_name="Saraswati Gramin Bank",
        ifsc_code="SYNB0004221",
        branch_name="Vatva GIDC Branch, Ahmedabad",
        held_out=False,
    ),
    "L5": SyntheticBank(
        layout_id="L5",
        bank_name="Coromandel Industrial Bank",
        ifsc_code="SYNB0005309",
        branch_name="Guindy Estate Branch, Chennai",
        held_out=True,
    ),
    "L6": SyntheticBank(
        layout_id="L6",
        bank_name="Sahyadri Commerce Bank",
        ifsc_code="SYNB0006418",
        branch_name="Okhla Phase III Branch, New Delhi",
        held_out=True,
    ),
}

# Small deny-list used by tests (M16 §9) to verify no real bank names appear.
REAL_BANK_DENYLIST: tuple[str, ...] = (
    "HDFC",
    "ICICI",
    "State Bank of India",
    "SBI",
    "Axis Bank",
    "Kotak",
    "Yes Bank",
    "IndusInd",
    "Punjab National",
    "Bank of Baroda",
    "Canara Bank",
)

_BUSINESS_PREFIXES = (
    "Aarohan",
    "Pragati",
    "Navjeevan",
    "Kalyani",
    "Sankalp",
    "Udyam",
    "Shikhar",
    "Prerna",
    "Nirman",
    "Tejasvi",
    "Dhruv",
    "Samriddhi",
)
_BUSINESS_SECTORS = (
    "Precision Components",
    "Packaging Solutions",
    "Agro Traders",
    "Textiles & Looms",
    "Polymer Works",
    "Electricals",
    "Cold Chain Logistics",
    "Auto Ancillaries",
)
_FIRST_NAMES = (
    "Rohan",
    "Meera",
    "Vikram",
    "Ananya",
    "Suresh",
    "Kavita",
    "Prashant",
    "Nandini",
    "Deepak",
    "Shruti",
)
_LAST_NAMES = (
    "Deshmukh",
    "Kulkarni",
    "Agarwal",
    "Subramanian",
    "Patel",
    "Chatterjee",
    "Nair",
    "Joshi",
    "Bhatia",
    "Reddy",
)
_CUSTOMER_COUNTERPARTIES = (
    "Kaveri Retail Distributors",
    "Triveni Engineering Works",
    "Malabar Hardware Mart",
    "Satpura Food Processing",
    "Godavari Buildcon Pvt Ltd",
    "Narmada Meditech Supplies",
    "Konkan Spices Co",
    "Cauvery Garment Exports",
)
_SUPPLIER_COUNTERPARTIES = (
    "Vanguard Raw Materials",
    "Apex Metal Alloys",
    "Shivalik Kraft Paper",
    "Dakshin Chemicals",
    "Meghdoot Freight Carriers",
    "Pratap Industrial Tools",
)
_LENDER_NAMES = (
    "Kautilya Fincorp Ltd",
    "Arthashastra Credit Capital",
    "Nidhi Business Finance",
)


@dataclass(frozen=True, slots=True)
class FictionalIdentity:
    business_name: str
    applicant_name: str
    alternate_holder_name: str
    pan: str
    gstin: str
    account_number: str
    account_last4: str
    address: str


def generate_fictional_identity(rng: random.Random) -> FictionalIdentity:
    """Deterministically build a fictional MSME identity with synthetic ZZ-prefixed PAN/GSTIN."""
    business_name = f"{rng.choice(_BUSINESS_PREFIXES)} {rng.choice(_BUSINESS_SECTORS)}"
    first = rng.choice(_FIRST_NAMES)
    last = rng.choice(_LAST_NAMES)
    applicant_name = f"{first} {last}"

    alt_first = rng.choice([n for n in _FIRST_NAMES if n != first])
    alt_last = rng.choice([n for n in _LAST_NAMES if n != last])
    alternate_holder_name = f"{alt_first} {alt_last} Holdings"

    letters = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    pan = (
        "ZZ"
        + "".join(rng.choice(letters) for _ in range(3))
        + f"{rng.randint(1000, 9999)}"
        + rng.choice(letters)
    )
    state_code = rng.choice(("27", "29", "24", "33", "07"))
    gstin = f"{state_code}{pan}1Z5"
    acct_num = f"9000{rng.randint(10000000, 99999999)}"
    plot_no = rng.randint(11, 299)
    city = rng.choice(("Pune", "Bengaluru", "Ahmedabad", "Chennai", "Nashik"))
    address = f"Plot {plot_no}, Synthetic Industrial Estate, {city}"

    return FictionalIdentity(
        business_name=business_name,
        applicant_name=applicant_name,
        alternate_holder_name=alternate_holder_name,
        pan=pan,
        gstin=gstin,
        account_number=acct_num,
        account_last4=acct_num[-4:],
        address=address,
    )


def pick_counterparties(rng: random.Random) -> tuple[list[str], list[str], str]:
    """Return (customers, suppliers, hidden_lender) for simulation."""
    customers = rng.sample(_CUSTOMER_COUNTERPARTIES, k=4)
    suppliers = rng.sample(_SUPPLIER_COUNTERPARTIES, k=3)
    lender = rng.choice(_LENDER_NAMES)
    return customers, suppliers, lender
