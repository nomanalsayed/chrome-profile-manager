#!/bin/bash
cd "$(dirname "$0")"
open "http://127.0.0.1:4789"
python3 server.py
