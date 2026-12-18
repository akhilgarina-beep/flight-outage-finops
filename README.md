# flight-outage-finops

Calculates airline revenue loss, staff idle cost, SLA penalties, and post-outage recovery drag per minute of cloud downtime.

## Features
* **Live Cloud Status Monitoring:** Polls public AWS and Microsoft Azure RSS status feeds.
* **Deterministic Replay Mode:** Simulate realistic outages instantly using JSON incident timelines.
* **Financial Risk Modeling:** Scales losses by incident severity, service impact weight, time-of-day traffic multipliers, and exponential post-outage recovery decay.
* **Executive Reporting:** Outputs Markdown post-mortems with confidence bands (Low / Expected / High) and multi-region failover ROI break-even math.

## Quick Start

```bash
# Install dependencies
pip install -r requirements.txt

# Run a simulated outage and export an executive report
python -m src.main --profile legacy_hub_carrier --replay data/sample_outages/aws_us_east_1_major.json

# Check live AWS status feed
python -m src.main --live AWS

# Run unit tests
pytest
