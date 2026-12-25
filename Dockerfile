FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends build-essential git procps && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt modules.txt ./
RUN pip install --no-cache-dir -r requirements.txt
# একবারে না হলে একটা একটা করে; কোনোটা ব্যর্থ হলেও ডিপ্লয় আটকাবে না
RUN pip install --no-cache-dir -c requirements.txt -r modules.txt || xargs -n1 sh -c 'pip install --no-cache-dir -c requirements.txt "$0" || echo "SKIPPED: $0"' < modules.txt
COPY . .
CMD ["python", "main.py"]
