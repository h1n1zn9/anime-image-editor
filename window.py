import argparse
import csv
import ctypes
from ctypes import wintypes
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import unicodedata
from datetime import datetime

from anime_editor.config import *
from anime_editor.text_utils import *
from anime_editor.file_ops import *
from anime_editor.metadata import worker_write_comment
from anime_editor.ocr_engine import ocr_image, append_ocr_log_row, write_ocr_log, worker_ocr_rename
from anime_editor.cli import dispatch_cli_if_requested
from anime_editor import runtime
from anime_editor.runtime import terminate_process_tree

IS_FROZEN = getattr(sys, "frozen", False)
BASE_DIR = os.path.dirname(os.path.abspath(sys.executable if IS_FROZEN else __file__))
RESOURCE_DIR = getattr(sys, "_MEIPASS", BASE_DIR)
WORKER_SCRIPT = os.path.join(RESOURCE_DIR, "window.py") if IS_FROZEN else os.path.abspath(__file__)
PIC_DIR = os.path.join(BASE_DIR, "pic")
ICON_PATH = os.path.join(RESOURCE_DIR, "001.ico") if os.path.exists(os.path.join(RESOURCE_DIR, "001.ico")) else os.path.join(BASE_DIR, "001.ico")
OCR_LOG_PATH = os.path.join(BASE_DIR, "ocr_log.csv")
FILE_LIST_PATH = os.path.join(BASE_DIR, "file_list.txt")

def find_python_executable(override=None, verify_candidate=False, required_modules=()):
    return runtime.find_python_executable(override, verify_candidate, required_modules, IS_FROZEN, RESOURCE_DIR)


def build_clean_child_env():
    return runtime.build_clean_child_env(IS_FROZEN, RESOURCE_DIR)


def main():
    from anime_editor.gui import main as studio
    studio()


if __name__ == "__main__":
    if not dispatch_cli_if_requested():
        main()
