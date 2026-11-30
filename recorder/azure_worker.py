"""One recording per Container Apps Job execution."""

import logging
import os

from azure_runtime import azure_env, run_worker
from storage import make_storage


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    env = azure_env()
    run_worker(make_storage(env), os.environ["RAADIO_JOB_KEY"], env)
