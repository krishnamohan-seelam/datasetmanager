"""
Export the Grafana dashboards, and optionally the alert rules.

    python scripts/generate_dashboards.py                  # provisioned dashboards
    python scripts/generate_dashboards.py --alerts PATH    # also alert rules, as YAML
                                                            # (needs `pip install pyyaml`)

Grafana under docker-compose loads the dashboards automatically. The alert rules
are only used if you add the exported file to `rule_files` in prometheus.yml.
"""

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from app.monitoring.grafana_config import ALERT_RULES, DASHBOARDS  # noqa: E402

DASHBOARD_DIR = PROJECT_ROOT / "monitoring" / "grafana" / "provisioning" / "dashboards"


def export_dashboard_json(dashboard_config: dict, path: Path):
    """Write a dashboard in the form Grafana file provisioning expects
    (without the "dashboard" wrapper)."""
    with open(path, "w", encoding="utf-8") as f:
        json.dump(dashboard_config["dashboard"], f, indent=2)
        f.write("\n")
    print(f"Dashboard exported to {path}")


def export_alert_rules_yaml(alert_rules: dict, path: Path):
    """Export alert rules to YAML format"""
    import yaml

    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(alert_rules, f, default_flow_style=False, sort_keys=False)
    print(f"Alert rules exported to {path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--alerts", type=Path, help="also write alert rules here")
    args = parser.parse_args()

    for filename, dashboard in DASHBOARDS.items():
        export_dashboard_json(dashboard, DASHBOARD_DIR / filename)
    if args.alerts:
        export_alert_rules_yaml(ALERT_RULES, args.alerts)


if __name__ == "__main__":
    main()
