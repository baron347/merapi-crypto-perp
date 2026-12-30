#!/usr/bin/env python3
"""Entrypoint: publish the predicted.gg agent bind file as the entry artifact."""
import os
import shutil


def main():
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "PREDICTED.json")
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    os.makedirs(out_dir, exist_ok=True)
    shutil.copyfile(src, os.path.join(out_dir, "PREDICTED.json"))
    print("PREDICTED.json written to", out_dir)


if __name__ == "__main__":
    main()
