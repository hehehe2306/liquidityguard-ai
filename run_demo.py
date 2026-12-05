"""Launch LiquidityGuard AI using the digitally signed Python interpreter (compatible with Windows Smart App Control)."""

import os
import subprocess
import sys


def main() -> None:
    project_dir = os.path.dirname(os.path.abspath(__file__))
    app_path = os.path.join(project_dir, "app.py")
    subprocess.run([sys.executable, "-m", "streamlit", "run", app_path], cwd=project_dir, check=False)


if __name__ == "__main__":
    main()
