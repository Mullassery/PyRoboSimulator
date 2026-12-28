"""PyRoboSimulator CLI"""
import argparse
from .cli_dashboard import PyRoboSimulatorDashboard

def main():
    parser = argparse.ArgumentParser(description='PyRoboSimulator World Engine')
    subparsers = parser.add_subparsers(dest='command')
    dashboard_parser = subparsers.add_parser('dashboard', help='Show what this installation can do')
    dashboard_parser.add_argument(
        '--static', action='store_true', help='has no effect, the output is always static'
    )
    dashboard_parser.add_argument('--export', type=str, metavar='FILE', help='write JSON to FILE')
    args = parser.parse_args()
    
    if args.command == 'dashboard':
        dashboard = PyRoboSimulatorDashboard()
        if args.export:
            dashboard.export_json(args.export)
        else:
            dashboard.run_dashboard()
    else:
        parser.print_help()

if __name__ == '__main__':
    main()
