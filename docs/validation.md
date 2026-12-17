# Comparison with SOCRATES

[SOCRATES](https://celestrak.org/SOCRATES/) is the public list of close approaches by CelesTrak. It
is computed by other software (STK) from the same public element sets, which makes it a good test of
the screening. `make validate-socrates` downloads the newest report, screens its first 72 hours and
matches both lists by pair of objects and time (within 5 minutes).

## Result

Report of 2026-12-15 22:53 UTC, 72 hours from 2026-12-15 08:00 UTC, 29,916 objects:

| Events that SOCRATES lists | Count | Found |
| --- | --- | --- |
| **Both sides used the same element sets** | **70,202** | **70,202 (100%)** |
| At least one object with another element set | 1,484 | 846 (57%) |
| With an object that we do not have or do not screen | 464 | not compared |

For the first row, half of the distances agree within 0.3 m and 95% within 0.5 m; the times agree
within 0.3 ms and 0.5 ms.

The second row is not a test of the screening. The report does not contain its element sets, only
their age, so our lake must hold a set of the same time. With the same element sets every event is
found, so the differences in this row come from the element sets: 54 more of these events are there
but just beyond 5 km, and 584 are not.

Both sides use the SGP4 orbit model. The comparison shows that the search loses no approach of the
report and that time and distance are right for that model. It says nothing about how well the model
describes the real orbits: CelesTrak puts the error after seven days at
[about 10 km](https://conference.sdo.esoc.esa.int/proceedings/sdc4/paper/2/SDC4-paper2.pdf).

## What only we have

892 of our approaches are of the kind that SOCRATES looks for, but not in its list:

| Reason | Count |
| --- | --- |
| Another element set | 532 |
| An object that is not in the report at all | 228 |
| Between 4.9 and 5 km | 8 |
| **Not explained** | **124** |

**Why SOCRATES does not list the 124 is not known.** What was measured:

- All 124 are within 5 km when SGP4 is evaluated directly at the time of the approach.
- The epochs of both sides agree within 43 seconds, the rounding of the report. Three of the 225
  objects have a second element set within 10 minutes of it, so for those it could be the other one.
- 85.5% of the pairs contain an object with an eccentricity above 0.02, against 3.7% of the pairs
  that both sides list.
- In 116 pairs the report lists one object first in other approaches, the place of the active
  satellite, and never the other object. So SOCRATES does screen these satellites.

## What the comparison found

The first version of the comparison also screened 13 objects that had already come down. Two of them,
30106 and 67587, get speeds of up to 152 million km/s from SGP4, without an error. The search distance
follows the two fastest objects, so in those steps every object is paired with every other one: 448
million pairs, or 7 GB for each worker, on a laptop with 24 GB. That version made the laptop
unresponsive. Now objects that have come down are left out, and so is every object above escape speed
([ADR-0009](adr/0009-screening-method.md)); the same comparison needs 3.4 GB.
