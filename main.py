"""Contest entry point: copy the bind receipt, byte for byte, and do nothing else. Offline."""
import os
import shutil

SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "PREDICTED.json")


def main(output="/output"):
    os.makedirs(output, exist_ok=True)
    shutil.copyfile(SOURCE, os.path.join(output, "PREDICTED.json"))


if __name__ == "__main__":
    main()
