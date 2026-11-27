"""
What every package may import, itself importing none of them: the settings
(config.py, from the environment and the .env file, which envfile.py reads
and writes), the errors a caller can act on (errors.py), periodic work
(background.py), importing a package's files (discovery.py), child
processes (procs.py) and how a data file of rows is read (datafiles.py).

Nothing is imported here, so importing one of them loads only what it needs
(config.py reads the .env file when it is imported).
"""

from pathlib import Path

# The project folder: where the .env file and the default data folders are, what a relative folder in the settings is
# read from, and the child processes' working directory.
PROJECT_ROOT = Path(__file__).resolve().parents[2]
# Where the packages are (src/ in the project folder): the child processes' PYTHONPATH.
SOURCE_ROOT = PROJECT_ROOT / "src"
