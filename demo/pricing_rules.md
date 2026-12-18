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

If the port of discharge is not stated, use the port nearest the destination: Genoa for Italy,
Rotterdam or Hamburg for everything else, whichever is the shorter haul.

## 2. Senior review

A priced draft goes to **senior review** instead of ready-to-approve if any of these is true:

- dangerous goods;
- total quote above EUR 10,000;
- no rate on file for the lane (see coverage below);
- out of gauge: any piece wider than 2.4 m, higher than 2.6 m or longer than 13.6 m;
- the only matching rate sheet has expired. Never price from an expired sheet.

## 3. Road

**Distance** comes from `distance_table_km.csv`.

**Groupage** (`road_groupage_tariff_2026Q3.csv`)
1. Chargeable weight = the highest of actual kg, cbm x 333 and loading metres x 1,850.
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

Convert USD to EUR with the `EURUSD` rate in `surcharges_and_fees.csv`.

**FCL** (`sea_fcl_rates_2026-09.csv`), per container:
ocean freight for the container type from the cheapest valid carrier, plus destination THC, plus
port-to-door haulage (the larger of the minimum and km x rate per km; 15 km if the destination is the
port city), plus origin pick-up if the incoterm is EXW or FCA, plus the dangerous-goods surcharge.
Then add once per shipment: documentation fee, customs clearance, and origin documentation for EXW or
FCA.

**LCL** (`sea_lcl_rates_2026-09.csv`)
1. W/M = the highest of 1, cbm and tonnes.
2. Ocean freight = USD per W/M x W/M.
3. Add CFS handling (EUR per W/M, minimum 75), documentation, customs clearance, origin pick-up for EXW
   or FCA, and the dangerous-goods surcharge.
4. Delivery from the port to the door is priced as road groupage from the port city.

## 5. Margin, rounding and validity

| Service | Target margin | Floor |
|---|---|---|
| Road groupage | 14% | 8% |
| Road FTL | 10% | 8% |
| Sea LCL | 15% | 10% |
| Sea FCL | 11% | 10% |

Margin is on price: price = cost / (1 - margin). Round to the nearest EUR 5. The rep may change the
margin, but never below the floor without senior approval.

Validity: road 14 days; sea 7 days or the rate sheet's valid-to date, whichever comes first.

## 6. Every draft must show

- the source email and attachment for each extracted field;
- each cost line with the rate sheet, row and valid dates it came from;
- the margin applied and the rule that sent the draft to its queue.
