import os
import sys

# leave no __pycache__ behind, in this process or the ones the tests start (run with python3 -B)
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
