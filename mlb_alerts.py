import json
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests


MLB_SCHEDULE_URL = "https://statsapi.mlb.com/api/v1/schedule"
STATE_FILE = Path("alerted_games.json")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()

# Blowout thresholds:
# 5th or 6th inning: 9+ runs
# 7th inning: 7+ runs
# 8th inning or later: 6+ runs
THRESHOLDS = {
    5: 9,
    6: 9,
    7: 7,
    8: 6,
    9: 6,
}


def load_state() -> dict:
    """Load previously sent alerts so games do not repeatedly notify."""
    if not STATE_FILE.exists():
        return {}

    try:
        with STATE_FILE.open("r", encoding="utf-8") as file:
            data = json.load(file)
            return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def save_state(state: dict) -> None:
    """Save alert history for future GitHub Actions runs."""
    with STATE_FILE.open("w", encoding="utf-8") as file:
        json.dump(state, file, indent=2, sort_keys=True)


def send_notification(title: str, message: str) -> None:
    """Send a push notification through ntfy."""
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
    """Retrieve today's MLB schedule and live scores."""
    local_date = datetime.now(ZoneInfo("America/Thunder_Bay")).date().isoformat()

    response = requests.get(
        MLB_SCHEDULE_URL,
        params={
            "sportId": 1,
            "date": local_date,
            "hydrate": "linescore",
        },
        timeout=20,
    )
    response.raise_for_status()

    data = response.json()
    games = []

    for date_entry in data.get("dates", []):
        games.extend(date_entry.get("games", []))

    return games


def determine_threshold(inning: int) -> int | None:
    if inning >= 8:
        return 6
    return THRESHOLDS.get(inning)


def main() -> int:
    state = load_state()
    games = get_games()
    state_changed = False

    live_statuses = {
        "In Progress",
        "Manager challenge",
        "Umpire review",
        "Delayed",
    }

    for game in games:
        status = game.get("status", {}).get("detailedState", "")

        if status not in live_statuses:
            continue

        game_id = str(game.get("gamePk"))
        linescore = game.get("linescore", {})
        inning = int(linescore.get("currentInning", 0) or 0)

        threshold = determine_threshold(inning)
        if threshold is None:
            continue

        teams = game.get("teams", {})
        away = teams.get("away", {})
        home = teams.get("home", {})

        away_name = away.get("team", {}).get("name", "Away team")
        home_name = home.get("team", {}).get("name", "Home team")

        away_score = int(away.get("score", 0) or 0)
        home_score = int(home.get("score", 0) or 0)
        margin = abs(home_score - away_score)

        if margin < threshold:
            continue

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

        # One alert for each threshold level reached.
        alert_key = f"{game_id}-{threshold}"

        if alert_key in state:
            continue

        inning_state = linescore.get("inningState", "")
        inning_ordinal = linescore.get("currentInningOrdinal", f"{inning}th")
        inning_description = f"{inning_state} {inning_ordinal}".strip()

        title = f"MLB blowout: {margin}-run lead"
        message = (
            f"{leader} lead {trailer} {leading_score}-{trailing_score}, "
            f"{inning_description}. Possible position-player pitching situation."
        )

        send_notification(title, message)
        print(f"Notification sent: {message}")

        state[alert_key] = {
            "game_id": game_id,
            "leader": leader,
            "trailer": trailer,
            "score": f"{leading_score}-{trailing_score}",
            "inning": inning,
            "margin": margin,
            "threshold": threshold,
            "sent_at": datetime.now(ZoneInfo("America/Thunder_Bay")).isoformat(),
        }
        state_changed = True

    if state_changed:
        save_state(state)
    else:
        print("No new blowout alerts.")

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
