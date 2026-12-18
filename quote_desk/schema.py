"""The extraction contract: what the AI returns for one email.

Every field carries its evidence: `source` names where it was read ("body", or an attachment name
optionally followed by "!<cell>" or " p.<n>") and `quote` is verbatim text from that source.
Several snippets may be joined with " … ". A field the email does not state is null: the model
never guesses and never prices. Countries are ISO 3166 alpha-2; dates are ISO yyyy-mm-dd.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

SNIPPET_SEPARATOR = " … "

Kind = Literal["quote_request", "reply", "chaser", "duplicate", "booking", "invoice",
               "carrier_offer", "auto_reply", "other"]
Service = Literal["groupage", "ftl", "fcl", "lcl"]


class Cited(BaseModel):
    source: str | None = Field(None, description='"body", or an attachment name, optionally with "!H12" or " p.1"')
    quote: str | None = Field(None, description="verbatim text from the source; several snippets joined with ' … '")


class Text(Cited):
    value: str | None = None


class Number(Cited):
    value: float | None = None


class Integer(Cited):
    value: int | None = None


class YesNo(Cited):
    value: bool | None = None


class Dimension(BaseModel):
    count: int
    length_cm: float
    width_cm: float
    height_cm: float


class Dimensions(Cited):
    value: list[Dimension] | None = None


class ContainerSpec(BaseModel):
    type: Literal["20GP", "40GP", "40HC"]
    count: int


class Containers(Cited):
    value: list[ContainerSpec] | None = None


class Extraction(BaseModel):
    email_id: str
    kind: Kind
    language: Literal["en", "de", "it"]
    service: Service | None = None
    origin_city: Text = Text()
    origin_country: Text = Text()
    destination_city: Text = Text()
    destination_country: Text = Text()
    pickup_date: Text = Text()  # pick-up (road) or cargo-ready (sea)
    pieces: Integer = Integer()
    gross_weight_kg: Number = Number()
    volume_cbm: Number = Number()
    loading_metres: Number = Number()
    dimensions: Dimensions = Dimensions()
    containers: Containers = Containers()
    incoterm: Text = Text()
    port_of_loading: Text = Text()
    port_of_discharge: Text = Text()
    dangerous_goods: YesNo = YesNo()
    un_number: Text = Text()
    adr_class: Text = Text()
    commodity: Text = Text()
    tail_lift: YesNo = YesNo()
    private_address: YesNo = YesNo()
    unreadable_reason: str | None = None


# Field order and labels for the request view.
FIELDS = [
    ("origin_city", "Origin"), ("origin_country", "Origin country"),
    ("destination_city", "Destination"), ("destination_country", "Destination country"),
    ("pickup_date", "Pick-up / cargo-ready date"), ("pieces", "Pieces"),
    ("gross_weight_kg", "Gross weight (kg)"), ("volume_cbm", "Volume (cbm)"),
    ("loading_metres", "Loading metres"), ("dimensions", "Dimensions"),
    ("containers", "Containers"), ("incoterm", "Incoterm"),
    ("port_of_loading", "Port of loading"), ("port_of_discharge", "Port of discharge"),
    ("dangerous_goods", "Dangerous goods"), ("un_number", "UN number"), ("adr_class", "Class"),
    ("commodity", "Commodity"), ("tail_lift", "Tail lift"), ("private_address", "Private address"),
]
