"""What this installation of PyRoboSimulator can do, for the command line"""

import json
import platform
from importlib.util import find_spec
from datetime import datetime
from typing import Optional, Dict, Any
from dataclasses import dataclass


@dataclass
class DashboardMetrics:
    timestamp: str
    title: str
    metrics: Dict[str, Any]
    alerts: list
    recommendations: list


def get_dashboard_impl(product_name: str):
    try:
        from rich.console import Console
        return RichDashboard(product_name)
    except ImportError:
        return SimpleDashboard(product_name)


class SimpleDashboard:
    def __init__(self, product_name: str):
        self.product_name = product_name

    def render(self, data: DashboardMetrics) -> None:
        print(f"\n{'='*80}\n✓ {data.title}\n  {data.timestamp}\n{'='*80}\n")
        for key, value in data.metrics.items():
            print(f"  {key}: {value}")
        for alert in data.alerts:
            print(f"  ! {alert}")


class RichDashboard:
    def __init__(self, product_name: str):
        self.product_name = product_name
        from rich.console import Console
        self.console = Console()

    def render(self, data: DashboardMetrics) -> None:
        from rich.markup import escape
        from rich.table import Table
        self.console.print(f"\n[bold cyan]✓ {data.title}[/bold cyan]")
        table = Table()
        table.add_column("Metric", style="cyan")
        table.add_column("Value", style="green")
        for key, value in data.metrics.items():
            table.add_row(key, escape(str(value)))
        self.console.print(table)
        for alert in data.alerts:
            self.console.print(f"[red]! {escape(alert)}[/red]")


def _available(extra: str, *packages: str) -> str:
    missing = [name for name in packages if find_spec(name) is None]
    return f"missing, pip install 'pyrobosimulator[{extra}]'" if missing else "installed"


class PyRoboSimulatorDashboard:
    def __init__(self, config_path: Optional[str] = None):
        self.config_path = config_path or "./pyrobosimulator.yaml"
        self.dashboard = get_dashboard_impl("PyRoboSimulator")

    def get_metrics(self) -> DashboardMetrics:
        """Facts about this installation. No simulation is running to report on."""
        from . import __version__

        alerts = []
        try:
            from ._core import Agent, AgentType, World

            world = World("self-test")
            world.add_agent(Agent("probe", AgentType.Robot))
            world.step(0.01)
            core = "working"
        except ImportError as exc:
            core = "missing"
            alerts.append(f"The compiled core could not be loaded: {exc}")
        return DashboardMetrics(
            datetime.now().isoformat(),
            "PyRoboSimulator installation",
            {
                "Version": __version__,
                "Python": platform.python_version(),
                "Platform": f"{platform.system()} {platform.machine()}",
                "Rust core": core,
                "Gymnasium / PettingZoo": _available("rl", "gymnasium", "pettingzoo"),
                "World generation": _available("worldgen", "anthropic", "pydantic"),
                "API server": _available(
                    "api", "anthropic", "fastapi", "pydantic", "requests", "uvicorn"
                ),
            },
            alerts,
            [],
        )

    def run_dashboard(self) -> None:
        self.dashboard.render(self.get_metrics())

    def export_json(self, output_file: str) -> None:
        metrics = self.get_metrics()
        with open(output_file, "w") as f:
            json.dump({"metrics": metrics.metrics, "alerts": metrics.alerts}, f, indent=2)
