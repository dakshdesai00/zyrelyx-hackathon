"""Typed inputs. Unknown fields are rejected and money is integer minor units."""
import unicodedata
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

Text = Annotated[str, AfterValidator(lambda s: unicodedata.normalize("NFC", s))]
Id = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{1,80}$")]
Minor = Annotated[int, Field(strict=True, gt=0, le=10**13)]
Currency = Literal["USD", "EUR", "GBP"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Proposal(Strict):
    idempotency_key: Id
    run_id: Id | None = None
    agent_id: Id
    action: Literal["PAYMENT", "FX_TRANSFER", "SWEEP"]
    source_account_id: Id
    destination_account_id: Id | None = None
    beneficiary_id: Id | None = None
    destination_fingerprint: Id | None = None
    amount_minor: Minor
    currency: Currency
    invoice_id: Id | None = None
    quote_id: Id | None = None
    purpose: Annotated[Text, Field(min_length=1, max_length=300)]

    @model_validator(mode="after")
    def shape(self):
        internal = self.destination_account_id is not None
        external = self.beneficiary_id is not None and self.destination_fingerprint is not None
        if self.action == "PAYMENT":
            if not external or internal or self.quote_id:
                raise ValueError("PAYMENT needs a beneficiary and fingerprint only")
        else:
            if not internal or self.beneficiary_id or self.destination_fingerprint or self.invoice_id:
                raise ValueError(f"{self.action} needs an internal destination account only")
            if self.destination_account_id == self.source_account_id:
                raise ValueError("source and destination must differ")
            if (self.action == "FX_TRANSFER") != (self.quote_id is not None):
                raise ValueError("quote_id is required for FX_TRANSFER and invalid otherwise")
        return self

    def document(self) -> dict:
        """Hashable form. run_id and idempotency_key are envelope data, not intent."""
        doc = self.model_dump(exclude={"idempotency_key", "run_id"})
        doc["amount_minor"] = str(self.amount_minor)
        return doc


class Policy(Strict):
    name: Annotated[Text, Field(min_length=1, max_length=80)]
    per_transaction_usd_minor: Minor
    review_threshold_usd_minor: Minor
    corridor_daily_usd_minor: dict[Annotated[str, Field(pattern=r"^[A-Z]{3}>[A-Z]{3}$")], Minor]
    corridor_daily_default_usd_minor: Minor
    counterparty_daily_usd_minor: Minor
    rolling_24h_usd_minor: Minor
    fx_max_age_seconds: Annotated[int, Field(strict=True, gt=0, le=86400)]
    fx_max_deviation_bps: Annotated[int, Field(strict=True, ge=0, le=10000)]

    def document(self) -> dict:
        doc = self.model_dump()
        for key, value in doc.items():
            if key.endswith("_minor"):
                doc[key] = {k: str(v) for k, v in value.items()} if isinstance(value, dict) else str(value)
        return doc
