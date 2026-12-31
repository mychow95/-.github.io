# Incoming files

Drop new files here. `python3 update_leads.py` (or the daily GitHub Action) reads them, adds the new
leads, re-scores EVERYTHING, then moves each file into `processed/`. Nothing is ever overwritten.

| File | What it adds |
| --- | --- |
| `leads.md` (or any `.md`) | The discovery agent's research leads. Duplicates are merged, and "times seen" goes up. |
| a `.csv` with the columns in `template.csv` | New neighbourhoods. Required: `code`, `name`, `council`, `health_rank`, `patients_per_gp`. |
| a `.csv` with the columns in `template-opportunities.csv` | New opportunities. Six scores from 1 to 5; strength out of 100 is worked out with the sheet's weights. |

If `gp_percentile` is blank for a neighbourhood it is estimated from leads already on the register and marked
"estimated". Outside the range we have evidence for, the lead is held as "Needs review".
