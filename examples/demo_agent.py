"""A scripted agent for trying the timeline page. It needs no AI model or API key.

It adds currency conversion to a small sales report, then deletes the code by
mistake. On the way, it asks to download today's rates from the European Central
Bank, and waits until you allow or block that. Start `agentbox serve`, open the link it prints, and run:

    python examples/demo_agent.py

Run it on the same computer as the server, with the same AGENTBOX_DATA if you set one.
"""
import argparse
import json
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from agentbox import Invalid, Recorder

SALES = """date,item,amount
2026-12-01,Notebook,12.50
2026-12-02,Desk lamp,40.00
2026-12-03,Chair,147.50
"""
REPORT = """import csv, sys

rows = csv.DictReader(open(sys.argv[1]))
total = sum(float(r["total"]) for r in rows)
print(f"Total sales: {total:.2f} USD")
"""
TEST = """from subprocess import check_output

def test_total():
    out = check_output(["python", "src/report.py", "sales.csv"])
    assert b"200.00 USD" in out
"""
FETCH = """import json, re, urllib.request

url = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
page = urllib.request.urlopen(url).read().decode()
usd = float(re.search("currency='USD' rate='([0-9.]+)'", page)[1])
json.dump({"base": "USD", "EUR": round(1 / usd, 4)}, open("rates.json", "w"))
print("Saved rates.json")
"""
FIXED = """echo '{"base": "USD", "EUR": 0.90}' > rates.json
"""
CONVERT = r"""cat > src/report.py <<'END'
import csv, json, sys

rates = json.load(open("rates.json"))
rows = csv.DictReader(open(sys.argv[1]))
total = sum(float(r["amount"]) for r in rows)
print(f"Total sales: {total:.2f} USD")
print(f"In euros: {total * rates['EUR']:.2f} EUR")
END
python src/report.py sales.csv"""

# (title, command) runs a command. (path, contents, None) writes a file.
STORY = [
    ("Look at the project", "cat sales.csv"),
    ("src/report.py", REPORT, None),
    ("Run the report", "python src/report.py sales.csv"),
    ("Fix the column name",
     """sed -i 's/"total"/"amount"/' src/report.py && python src/report.py sales.csv"""),
    ("tests/test_report.py", TEST, None),
    ("src/fetch_rates.py", FETCH, None),
    ("Download exchange rates", "python src/fetch_rates.py"),  # asks the owner
    ("Convert the total to euros", CONVERT),
    ("Clean up temporary files", ["rm", "-r", "src", "tests"]),  # the mistake
    ("Run the report again", "python src/report.py sales.csv"),
]


def start_run():
    """The owner's part: start a run and give the agent its own token."""
    with tempfile.TemporaryDirectory() as folder:
        Path(folder, "sales.csv").write_bytes(SALES.encode())
        name = "Add currency conversion to the sales report"
        try:
            run = Recorder().start(name, folder, network="ask")
        except Invalid as e:  # an old Docker
            print(f"{e}. Starting without any network instead.")
            run = Recorder().start(name, folder)
    return run["id"], run["agent_token"]


class Agent:
    """Uses only what a real agent would have: the API and its run's token."""

    def __init__(self, server, run, token):
        self.url, self.token = f"{server}/runs/{run}", token

    def send(self, method, path, body):
        request = urllib.request.Request(self.url + path, body, method=method,
                                         headers={"Authorization": f"Bearer {self.token}"})
        with urllib.request.urlopen(request, timeout=300) as response:
            return json.load(response)

    def act(self, name, content, *rest):
        if rest:
            return self.send("PUT", f"/files?path={name}", content.encode())
        return self.send("POST", "/exec", json.dumps({"title": name, "command": content}).encode())


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--server", default="http://127.0.0.1:8700")
    parser.add_argument("--pause", type=float, default=1.3, help="seconds between steps")
    args = parser.parse_args()
    try:
        urllib.request.urlopen(f"{args.server}/healthz", timeout=5).close()
    except OSError:
        sys.exit(f"nothing answers at {args.server}; start it with: agentbox serve")
    run, token = start_run()
    print(f"run {run}")
    agent = Agent(args.server, run, token)
    downloaded = True
    for action in STORY:
        time.sleep(args.pause)
        if action[1] == CONVERT and not downloaded:
            action = ("Use a fixed rate instead", FIXED + CONVERT)
        if action[0] == "Download exchange rates":
            print("asking for a website; answer on the timeline page")
        try:
            done = agent.act(*action)
            step = done["step"]
        except urllib.error.HTTPError as e:
            hint = " (does the server use the same AGENTBOX_DATA?)" if e.code == 401 else ""
            sys.exit(f"the server refused: {e.read().decode(errors='replace')}{hint}")
        print(f"step {step}: {action[0]}")
        if action[0] == "Download exchange rates":
            downloaded = done["exit_code"] == 0
    print("The agent deleted its own code. Go back to step 8 on the timeline page.")


if __name__ == "__main__":
    main()
