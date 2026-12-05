#!/bin/bash
DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" >/dev/null 2>&1 && pwd )"
cd "$DIR"

if [ ! -d "venv" ]; then
    echo "Creating virtual environment for litter listener..."
    python3 -m venv venv
    source venv/bin/activate
    pip install --upgrade pip
    pip install -r listener/requirements.txt
else
    source venv/bin/activate
    pip install -q -r listener/requirements.txt
fi

exec python3 listener/listener.py
