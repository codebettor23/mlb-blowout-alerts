import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests


MLB_SCHEDULE_URL = "https://statsapi.mlb.com/api/v1/schedule"
STATE_FILE = Path("alerted_games.json")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
BLOWOUT_MARGIN = 10
LOCAL_TZ = ZoneInfo("America/Thunder_Bay")


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {}

    try:
        with STATE_FILE.open("r", encoding="utf-8") as file:
            data = json.load(file)
            return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def save_state(state: dict) -> None:
    with STATE_FILE.open("w", encoding="utf-8") as file:
        json.dump(state, file, indent=2, sort_keys=True)


def send_notification(title: str, message: str) -> None:
    if not NTFY_TOPIC:
        raise RuntimeError("The NTFY_TOPIC GitHub secret is missing.")

    response = requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers={
            "Title": title,
            "Priority": "high",
            "Tags": "baseball,warning",
        },
        timeout=20,
    )
    response.raise_for_status()


def get_games() -> list[dict]:
    """Retrieve yesterday's and today's MLB games with inning-by-inning scores."""
    today = datetime.now(LOCAL_TZ).date()
    start_date = (today - timedelta(days=1)).isoformat()
    end_date = today.isoformat()

    response = requests.get(
        MLB_SCHEDULE_URL,
        params={
            "sportId": 1,
            "startDate": start_date,
            "endDate": end_date,
            "hydrate": "linescore",
        },
        timeout=20,
    )
    response.raise_for_status()

    games = []
    for date_entry in response.json().get("dates", []):
        games.extend(date_entry.get("games", []))
    return games


def ordinal(number: int) -> str:
    if 10 <= number % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


def first_ten_run_lead(linescore: dict) -> dict | None:
    """Return the first half-inning where either team reached a 10-run lead."""
    away_total = 0
    home_total = 0

    for inning in linescore.get("innings", []):
        inning_number = int(inning.get("num", 0) or 0)

        away_runs = inning.get("away", {}).get("runs")
        if away_runs is not None:
            away_total += int(away_runs or 0)
            margin = abs(away_total - home_total)
            if margin >= BLOWOUT_MARGIN:
                return {
                    "half": "Top",
                    "inning": inning_number,
                    "away_score": away_total,
                    "home_score": home_total,
                    "margin": margin,
                }

        home_runs = inning.get("home", {}).get("runs")
        if home_runs is not None:
            home_total += int(home_runs or 0)
            margin = abs(home_total - away_total)
            if margin >= BLOWOUT_MARGIN:
                return {
                    "half": "Bottom",
                    "inning": inning_number,
                    "away_score": away_total,
                    "home_score": home_total,
                    "margin": margin,
                }

    # Fallback for an unusual live feed with no inning breakdown.
    teams = linescore.get("teams", {})
    away_score = int(teams.get("away", {}).get("runs", 0) or 0)
    home_score = int(teams.get("home", {}).get("runs", 0) or 0)
    margin = abs(home_score - away_score)

    if margin >= BLOWOUT_MARGIN:
        return {
            "half": linescore.get("inningState", "During"),
            "inning": int(linescore.get("currentInning", 0) or 0),
            "away_score": away_score,
            "home_score": home_score,
            "margin": margin,
        }

    return None


def main() -> int:
    state = load_state()
    games = get_games()
    state_changed = False

    for game in games:
        game_id = str(game.get("gamePk"))
        if not game_id or game_id in state:
            continue

        status_code = game.get("status", {}).get("abstractGameCode", "")
        if status_code not in {"L", "F"}:
            continue

        linescore = game.get("linescore", {})
        event = first_ten_run_lead(linescore)
        if event is None:
            continue

        teams = game.get("teams", {})
        away_name = teams.get("away", {}).get("team", {}).get("name", "Away team")
        home_name = teams.get("home", {}).get("team", {}).get("name", "Home team")

        away_score = event["away_score"]
        home_score = event["home_score"]

        if home_score > away_score:
            leader = home_name
            trailer = away_name
            leading_score = home_score
            trailing_score = away_score
        else:
            leader = away_name
            trailer = home_name
            leading_score = away_score
            trailing_score = home_score

        inning_description = f"{event['half']} {ordinal(event['inning'])}"
        final_or_live = "completed-game catch-up" if status_code == "F" else "live"

        title = f"MLB 10-run lead: {leader}"
        message = (
            f"{away_name} vs. {home_name}: {leader} first reached a "
            f"{event['margin']}-run lead at {leading_score}-{trailing_score} "
            f"in the {inning_description} ({final_or_live})."
        )

        send_notification(title, message)
        print(f"Notification sent: {message}")

        state[game_id] = {
            "game_id": game_id,
            "teams": f"{away_name} vs. {home_name}",
            "leader": leader,
            "trailer": trailer,
            "score_when_first_detected": f"{leading_score}-{trailing_score}",
            "inning": inning_description,
            "margin": event["margin"],
            "game_status": final_or_live,
            "sent_at": datetime.now(LOCAL_TZ).isoformat(),
        }
        state_changed = True

    if state_changed:
        save_state(state)
    else:
        print("No new 10-run leads in yesterday's or today's games.")

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except requests.RequestException as error:
        print(f"Network/API error: {error}", file=sys.stderr)
        sys.exit(1)
    except Exception as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(1)
