# Pricing rules for the demo data

> House rules for turning an extracted request into a priced draft quote. Deterministic: the model
> extracts and flags, **these rules calculate every euro**. All rates come from `rate_sheets/`.
> Synthetic test data: the company and its rates are fictional.

## 1. Required information per service

A request goes to **missing information** if any required item is absent or vague. List every missing
item in one clarification email.

| Service | Required |
|---|---|
| Road groupage | origin city or postcode, destination city or postcode, pick-up date, number of pallets or pieces, dimensions or volume, gross weight |
| Road FTL | origin, destination, pick-up date |
| Sea FCL | port of loading or origin city, destination, container type and count, incoterm, cargo-ready date |
| Sea LCL | port of loading or origin city, destination, volume, gross weight, incoterm, cargo-ready date |
| Any dangerous goods | UN number and class |

Only values the citation check confirms count. A quantity of zero or less, or a container count that is not a whole number of at least 1, is treated as missing: the customer is asked for it.

If the port of discharge is not stated, use the port nearest the destination: Genoa for Italy,
Rotterdam or Hamburg for everything else, whichever is the shorter haul.

## 2. Senior review

A priced draft goes to **senior review** instead of ready-to-approve if any of these is true:

- dangerous goods. This fails closed: a request goes to senior review when the AI's dangerous-goods answer cannot be confirmed from the email, when a UN number or class is confirmed without a declaration, or when a deterministic scan of everything the customer sent (English, German, Italian; negations such as "no dangerous goods" are ignored) finds dangerous-goods wording the AI did not report;
- total quote above EUR 10,000;
- no rate on file for the lane (see coverage below);
- out of gauge: any piece wider than 2.4 m, higher than 2.6 m or longer than 13.6 m;
- the only matching rate sheet has expired. Never price from an expired sheet;
- the email looks like it addresses the AI, or the AI reports instructions addressed to it;
- the email names only services other than the one the AI read;
- the sea Incoterm is not EXW, FCA or FOB (see section 4);
- a rate row looks wrong: a zero or negative rate or a zero total cost (refused, never priced), or two different rows valid for the same fee, band or exchange rate (priced, and flagged so a person decides which row is right);
- the cargo is heavier than the containers can carry (section 4), or non-stackable groupage has no floor area;
- an attachment could not be read, even though the required details were confirmed elsewhere.

## 3. Road

**Distance** comes from `distance_table_km.csv`.

**Groupage** (`road_groupage_tariff_2026Q3.csv`)
1. Chargeable weight = the highest of actual kg, cbm x 333 and loading metres x 1,850. For cargo that is not stackable, the loading metres are the floor area divided by the trailer width of 2.4 m (the floor area is needed; without it the request goes to senior review).
2. Pick the distance band and the weight column for the chargeable weight.
3. Freight = the larger of the minimum charge and (rate per 100 kg x chargeable kg / 100).
4. Add the fuel surcharge for the pick-up month, as a percentage of freight.
5. Add accessorials: dangerous goods, tail lift, private address.
6. Coverage: both countries must be in the tariff's `network_countries`.

**FTL** (`road_ftl_rates_2026Q3.csv`)
1. Use the cheapest carrier valid on the pick-up date for the exact city pair.
2. Add the fuel surcharge and the FTL dangerous-goods surcharge.
3. Coverage: the city pair must exist in the sheet.

## 4. Sea

Convert USD to EUR with the `EURUSD` rate in `surcharges_and_fees.csv`. The rate must be valid on the pricing date, is cited in the draft (`fx`), and its valid-to date can shorten the quote's validity like any other row.

**Incoterm scope.** The house rule quotes the importer's side. EXW and FCA: origin pick-up and export clearance, ocean freight and destination charges. FOB: ocean freight and destination charges. Any other term (CFR, CIF, CPT, CIP, DAP, DPU, DDP, FAS) or none is priced on the FOB scope and flagged for senior review, never quoted silently.

**FCL** (`sea_fcl_rates_2026-09.csv`), per container:
ocean freight for the container type from the cheapest valid carrier (cargo heavier than the container's maximum payload, 28,000 kg for 20GP and 26,500 kg for 40GP and 40HC, goes to senior review), plus destination THC, plus
port-to-door haulage (the larger of the minimum and km x rate per km; 15 km if the destination is the
port city), plus origin pick-up if the incoterm is EXW or FCA, plus the dangerous-goods surcharge.
Then add once per shipment: documentation fee, customs clearance, and origin documentation for EXW or
FCA.

**LCL** (`sea_lcl_rates_2026-09.csv`)
1. W/M = the highest of the row's minimum W/M, cbm and tonnes.
2. Ocean freight = USD per W/M x W/M, from the cheapest valid consolidator.
3. Add CFS handling (EUR per W/M, with the minimum stated in the CFS row, else 75), documentation, customs clearance, origin pick-up for EXW
   or FCA, and the dangerous-goods surcharge.
4. Delivery from the port to the door is priced as road groupage from the port city.

## 5. Margin, rounding and validity

| Service | Target margin | Floor |
|---|---|---|
| Road groupage | 14% | 8% |
| Road FTL | 10% | 8% |
| Sea LCL | 15% | 10% |
| Sea FCL | 11% | 10% |

Margin is on price: price = cost / (1 - margin). Round to the nearest EUR 5, but round up to the next EUR 5 when rounding down would leave a margin below the requested margin or the floor (whichever is lower). A price is never below cost. The rep may change the
margin, but never below the floor without senior approval, and a senior approval below the floor needs a written reason.

Validity: road 14 days; sea 7 days; in both cases never beyond the valid-to date of any rate row (or the exchange rate) the price uses, whichever comes first. Outside demo mode a quote past its validity, or priced from a row that has expired or changed since, cannot be approved or sent until it is priced again.

## 6. Every draft must show

- the source email and attachment for each extracted field;
- each cost line with the rate sheet, row and valid dates it came from;
- the margin applied and the rule that sent the draft to its queue.

The email to the customer shows confirmed values and the cost lines included, and says what is not included (import duties and taxes, insurance, anything not listed). It does not call the price "all-in".
