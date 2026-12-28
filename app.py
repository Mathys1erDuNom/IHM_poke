import os
import hmac
import json
import secrets
from contextlib import contextmanager
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from urllib.parse import urlencode

import psycopg2
import psycopg2.extras
import requests
from dotenv import load_dotenv
from flask import Flask, g, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from battle.data import BattleData, normalize_name
from battle.enemy import EnemyGenerator
from battle.engine import BattleEngine

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")
DISCORD_CLIENT_ID = os.getenv("DISCORD_CLIENT_ID")
DISCORD_CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET")
DISCORD_REDIRECT_URI = os.getenv("DISCORD_REDIRECT_URI")
DISCORD_API_BASE = "https://discord.com/api/v10"

# Remplacement manuel de certains IDs Discord par des pseudos affichés dans l'interface.
# Clé : id Discord (chaîne), Valeur : pseudo affiché.
DISCORD_NAME_OVERRIDES = {
    "456489148061319179": "CrocoBien",
    "457837540452335636": "Le grand Mamba",
    "387534030536704001": "Hepok",
    "763820311098425356": "Maelys",
    "280745299981500418": "Jean Prout",
    "406861648415031297": "TurbbbooGlen",
    "341614540334825472": "LeGauth"
}

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
IMAGES_GIF_DIR = os.path.join(BASE_DIR, "images", "gif")
POKEMON_DATA_DIR = os.path.join(BASE_DIR, "POKEMON")
QUIZ_QUESTIONS_PATH = os.path.join(BASE_DIR, "quiz_questions.json")

app = Flask(
    __name__,
    template_folder=os.path.join(BASE_DIR, "templates"),
    static_folder=os.path.join(BASE_DIR, "static"),
)
app.secret_key = os.getenv("FLASK_SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    # Activé par défaut ; mettre SESSION_COOKIE_SECURE=0 uniquement pour tester en http local
    SESSION_COOKIE_SECURE=os.getenv("SESSION_COOKIE_SECURE", "1").lower() in {"1", "true", "yes"},
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
)
BATTLE_DATA = BattleData()
BATTLE_ENGINE = BattleEngine(BATTLE_DATA)
BATTLE_ENEMIES = EnemyGenerator(BATTLE_DATA)


@contextmanager
def get_cursor():
    """Ouvre une connexion + un curseur le temps d'une requête, puis referme proprement."""
    conn = psycopg2.connect(DATABASE_URL, sslmode="require")
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        yield cur
        conn.commit()
    finally:
        conn.close()


def ensure_table_exists():
    """
    Crée la table new_captures si elle n'existe pas encore sur cette base
    (même schéma que le bot Discord). Évite un 500 si l'appli web pointe
    vers une base fraîchement créée ou pas encore initialisée par le bot.
    """
    conn = psycopg2.connect(DATABASE_URL, sslmode="require")
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS new_captures (
                user_id     TEXT,
                name        TEXT,
                ivs         JSONB,
                stats       JSONB,
                image       TEXT,
                type        JSONB,
                attacks     JSONB,
                current_xp  INT DEFAULT 0,
                xp_evo      INT DEFAULT 0,
                evo         JSONB DEFAULT '{"name": "pas evo", "file": "pas evo"}'::jsonb,
                captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
        cur.execute("""
            ALTER TABLE new_captures
            ADD COLUMN IF NOT EXISTS captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS argent (
                user_id TEXT PRIMARY KEY,
                balance INTEGER DEFAULT 0
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS quiz_daily_uses (
                user_id TEXT NOT NULL,
                play_date DATE NOT NULL,
                PRIMARY KEY (user_id, play_date)
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS quiz_used_challenges (
                challenge_id TEXT PRIMARY KEY,
                used_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS web_battles (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                state JSONB NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS badges (
                user_id TEXT,
                badge_id INT,
                UNIQUE(user_id, badge_id)
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS league_champion (
                id INT PRIMARY KEY CHECK (id = 1),
                player_id TEXT NOT NULL,
                team JSONB NOT NULL,
                won_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
        cur.execute("""
            ALTER TABLE league_champion
            ADD COLUMN IF NOT EXISTS last_paid_on DATE NOT NULL DEFAULT CURRENT_DATE;
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS league_attempts (
                id BIGSERIAL PRIMARY KEY,
                user_id TEXT NOT NULL,
                attempted_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS league_attempts_user_idx ON league_attempts (user_id, attempted_at DESC);
        """)
        conn.commit()
    finally:
        conn.close()


def get_display_name(user_id):
    """Retourne le pseudo override si défini, sinon l'ID brut."""
    user_id_str = str(user_id)
    return DISCORD_NAME_OVERRIDES.get(user_id_str, user_id_str)


def get_leaderboard(discord_user=None):
    with get_cursor() as cur:
        cur.execute("""
            SELECT user_id, balance
            FROM argent
            ORDER BY balance DESC, user_id ASC
            LIMIT 10
        """)
        rows = cur.fetchall()

    return [
        {
            "user_id": row["user_id"],
            "balance": row["balance"],
            "display_name": (
                discord_user["name"]
                if discord_user and str(row["user_id"]) == discord_user["id"]
                else get_display_name(row["user_id"])
            ),
        }
        for row in rows
    ]


def get_owned_badge_names(user_id):
    with get_cursor() as cur:
        cur.execute("SELECT badge_id FROM badges WHERE user_id = %s", (str(user_id),))
        owned_ids = {row["badge_id"] for row in cur.fetchall()}
    with open(os.path.join(BASE_DIR, "badges.json"), encoding="utf-8") as badges_file:
        badge_catalog = json.load(badges_file)
    return {badge["name"] for badge in badge_catalog if badge["id"] in owned_ids}


def is_rocket_event_active():
    try:
        with get_cursor() as cur:
            cur.execute("""
                SELECT active AND (ends_at IS NULL OR ends_at > now()) AS actif
                FROM event_status WHERE event_name = 'rocket'
            """)
            row = cur.fetchone()
        return bool(row and row["actif"])
    except psycopg2.Error:
        return False


def regions_visibles(user_id):
    # La région Rocket n'est proposée que pendant l'event Rocket
    rocket_active = is_rocket_event_active()
    return [region for region in regions_with_defeated(user_id) if region["id"] != "rocket" or rocket_active]


def regions_with_defeated(user_id):
    # Un dresseur est "déjà vaincu" seulement si le joueur possède son badge
    owned_badges = get_owned_badge_names(user_id)
    return [
        {**region, "teams": [{**team, "defeated": team.get("badge") in owned_badges} for team in region["teams"]]}
        for region in BATTLE_DATA.regions
    ]


def get_badges_by_region(user_id):
    with get_cursor() as cur:
        cur.execute("SELECT badge_id FROM badges WHERE user_id = %s", (str(user_id),))
        owned_badges = {row["badge_id"] for row in cur.fetchall()}

    with open(os.path.join(BASE_DIR, "badges.json"), encoding="utf-8") as badges_file:
        badge_catalog = json.load(badges_file)

    rocket_active = is_rocket_event_active()
    regions = []
    for generation, region in enumerate(BATTLE_DATA.regions, start=1):
        # Les badges Team Rocket ne sont visibles que pendant l'event Rocket
        if region["id"] == "rocket" and not rocket_active:
            continue
        badges = []
        for badge in badge_catalog:
            if badge.get("generation") != generation:
                continue
            badges.append({
                **badge,
                "owned": badge["id"] in owned_badges,
                "image_filename": os.path.basename(badge.get("image", "")),
            })
        regions.append({"name": region["name"], "badges": badges})
    return regions


def quiz_answer_digest(challenge_id, answer):
    message = f"{challenge_id}:{answer}".encode("utf-8")
    return hmac.new(app.secret_key.encode("utf-8"), message, "sha256").hexdigest()


def load_quiz_questions():
    with open(QUIZ_QUESTIONS_PATH, encoding="utf-8") as questions_file:
        questions = json.load(questions_file)
    if not isinstance(questions, list) or not questions:
        raise ValueError("Le fichier du quiz doit contenir au moins une question.")
    return questions


QUIZ_TIMEZONE = ZoneInfo("Europe/Paris")


def quiz_next_reset():
    """Prochain minuit, heure de Paris : le quiz se remet à zéro à ce moment-là."""
    tomorrow = datetime.now(QUIZ_TIMEZONE).date() + timedelta(days=1)
    return datetime.combine(tomorrow, time.min, tzinfo=QUIZ_TIMEZONE)


def claim_quiz_today(user_id):
    """Réserve la question du jour ; False si l'utilisateur l'a déjà eue aujourd'hui (heure de Paris)."""
    today = datetime.now(QUIZ_TIMEZONE).date()
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO quiz_daily_uses (user_id, play_date)
            VALUES (%s, %s)
            ON CONFLICT DO NOTHING
            RETURNING play_date
        """, (user_id, today))
        return cur.fetchone() is not None


def choose_quiz_question():
    questions = load_quiz_questions()
    valid_indices = set(range(len(questions)))
    remaining = session.get("quiz_questions_remaining", [])
    if not isinstance(remaining, list):
        remaining = []
    remaining = [
        index for index in remaining
        if type(index) is int and index in valid_indices
    ]

    if not remaining:
        remaining = list(valid_indices)
        secrets.SystemRandom().shuffle(remaining)

    question_index = remaining.pop()
    session["quiz_questions_remaining"] = remaining
    return questions[question_index]


def load_pokemon_catalog():
    pokemons = []
    for filename in sorted(os.listdir(POKEMON_DATA_DIR)):
        if not filename.lower().endswith(".json"):
            continue
        if filename.lower().startswith("pokemon_mega"):  # pas de méga-évolutions dans les récompenses du quiz
            continue
        file_path = os.path.join(POKEMON_DATA_DIR, filename)
        with open(file_path, encoding="utf-8") as pokemon_file:
            entries = json.load(pokemon_file)
        if isinstance(entries, list):
            pokemons.extend(
                pokemon for pokemon in entries
                if isinstance(pokemon, dict)
                and pokemon.get("name")
                and pokemon.get("stats")
            )

    if not pokemons:
        raise ValueError("Aucun Pokémon valide dans le dossier POKEMON.")
    return pokemons


def choose_random_pokemon_reward():
    shiny_reward = secrets.randbelow(64) == 0
    pokemon_pool = [
        pokemon
        for pokemon in load_pokemon_catalog()
        if pokemon["name"].lower().endswith("_shiny") == shiny_reward
    ]
    if not pokemon_pool:
        raise ValueError("Aucun Pokémon disponible pour cette variante.")
    return secrets.choice(pokemon_pool)


ensure_table_exists()


@app.route("/")
def index():
    discord_user = session.get("discord_user")
    return render_template(
        "index.html",
        leaderboard=get_leaderboard(discord_user),
        discord_user=discord_user,
        badges_by_region=get_badges_by_region(discord_user["id"]) if discord_user else None,
    )


@app.route("/compte")
def compte():
    discord_user = session.get("discord_user")
    if not discord_user:
        return redirect(url_for("connexion"))
    with get_cursor() as cur:
        league_at = league_available_at(cur, discord_user["id"])
    return render_template(
        "compte.html",
        leaderboard=get_leaderboard(discord_user),
        discord_user=discord_user,
        league_available_at=league_at,
        badges_by_region=get_badges_by_region(discord_user["id"]),
    )


@app.route("/pokedex")
def pokedex():
    return render_template("pokedex.html")


@app.route("/connexion")
def connexion():
    errors = {
        "not_configured": "La connexion Discord n’est pas encore configurée par l’administrateur.",
        "cancelled": "La connexion Discord a été annulée.",
        "invalid_state": "La demande de connexion a expiré. Réessaie.",
        "oauth_failed": "La connexion Discord a échoué. Réessaie.",
    }
    return render_template("connexion.html", error=errors.get(request.args.get("error")))


@app.route("/mes-pokemons")
def mes_pokemons():
    discord_user = session.get("discord_user")
    if not discord_user:
        return redirect(url_for("connexion"))
    return render_template("pokedex.html", discord_user=discord_user)


def _owned_battle_pokemon(user_id):
    with get_cursor() as cur:
        cur.execute("""
            SELECT name, ivs, stats, image, attacks, captured_at
            FROM new_captures
            WHERE user_id = %s
            ORDER BY captured_at DESC, name ASC
        """, (user_id,))
        rows = cur.fetchall()
    output = []
    for row in rows:
        battler = BATTLE_DATA.player_battler(row)
        if not battler:
            continue
        output.append({
            "name": battler["name"],
            "species": battler["species"],
            "types": battler["types"],
            "stats": battler["stats"],
            "ivs": battler["ivs"],
            "max_hp": battler["max_hp"],
            "gif_url": battler["gif_url"],
            "image": battler["image"],
            "captured_at": row.get("captured_at").isoformat() if hasattr(row.get("captured_at"), "isoformat") else row.get("captured_at"),
        })
    return output


def league_available_at(cur, user_id):
    """Date à partir de laquelle le joueur peut re-défier le champion ; None si c'est possible maintenant."""
    cur.execute("""
        SELECT attempted_at + INTERVAL '3 days' AS available_at
        FROM league_attempts
        WHERE user_id = %s AND attempted_at > NOW() - INTERVAL '3 days'
        ORDER BY attempted_at DESC
        LIMIT 1
    """, (user_id,))
    row = cur.fetchone()
    return row["available_at"] if row else None


def is_league_champion(cur, user_id):
    """Vrai si l'utilisateur est actuellement le Champion de la Ligue."""
    cur.execute("SELECT player_id, team FROM league_champion WHERE id = 1")
    row = cur.fetchone()
    return bool(row) and row["player_id"] == user_id


LEAGUE_CHAMPION_DAILY_GOLD = 300


def pay_league_champion_daily(cur):
    """Verse 300 Croco Dollars par jour écoulé depuis le dernier versement au Champion de la Ligue."""
    # shortcut: calcul paresseux au passage d'une requête, pas de tâche planifiée ; à remplacer par un cron si besoin de versements à heure fixe
    cur.execute("SELECT player_id, last_paid_on, CURRENT_DATE AS today FROM league_champion WHERE id = 1 FOR UPDATE")
    row = cur.fetchone()
    if not row or row["last_paid_on"] >= row["today"]:
        return
    days = (row["today"] - row["last_paid_on"]).days
    cur.execute("UPDATE league_champion SET last_paid_on = %s WHERE id = 1", (row["today"],))
    cur.execute("""
        INSERT INTO argent (user_id, balance)
        VALUES (%s, %s)
        ON CONFLICT (user_id)
        DO UPDATE SET balance = argent.balance + EXCLUDED.balance
    """, (row["player_id"], days * LEAGUE_CHAMPION_DAILY_GOLD))


def viewer_is_champion():
    """Statut du visiteur connecté, calculé une fois par requête."""
    discord_user = session.get("discord_user")
    if not discord_user:
        return False
    if "is_champion" not in g:
        with get_cursor() as cur:
            pay_league_champion_daily(cur)
            g.is_champion = is_league_champion(cur, discord_user["id"])
    return g.is_champion


@app.context_processor
def inject_champion():
    return {"is_champion": viewer_is_champion()}


def league_champion_team(cur):
    """Équipe du Champion de la Ligue : celle du dernier vainqueur, sinon l'équipe par défaut."""
    cur.execute("SELECT player_id, team FROM league_champion WHERE id = 1")
    row = cur.fetchone()
    if row:
        battlers = [BATTLE_DATA.player_battler(record) for record in row["team"]]
        battlers = [battler for battler in battlers if battler]
        if battlers:
            return battlers
    return BATTLE_ENEMIES.definition_team(BATTLE_DATA.league_team)


@app.route("/combat")
def combat_setup():
    discord_user = session.get("discord_user")
    if not discord_user:
        return redirect(url_for("connexion"))
    pokemon = _owned_battle_pokemon(discord_user["id"])
    default_mode = request.args.get("mode", "team")
    with get_cursor() as cur:
        league_at = league_available_at(cur, discord_user["id"])
    if default_mode not in {"team", "waves", "league"} or (default_mode == "league" and (viewer_is_champion() or league_at)):
        default_mode = "team"
    return render_template(
        "combat_select.html",
        discord_user=discord_user,
        league_available_at=league_at,
        pokemon=pokemon,
        regions=regions_visibles(discord_user["id"]),
        max_team_size=BATTLE_DATA.config["combat"]["max_team_size"],
        default_mode=default_mode,
    )


@app.route("/combat/<battle_id>")
def combat_view(battle_id):
    if not session.get("discord_user"):
        return redirect(url_for("connexion"))
    return render_template("combat.html", battle_id=battle_id)


@app.route("/api/battles", methods=["POST"])
def create_battle():
    discord_user = session.get("discord_user")
    if not discord_user:
        return jsonify({"error": "Authentification requise."}), 401
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Requête de combat invalide."}), 400
    mode = payload.get("mode")
    names = payload.get("pokemon_names")
    enemy_mode = payload.get("enemy_mode", "predefined")
    region_id = payload.get("region_id")
    max_team_size = BATTLE_DATA.config["combat"]["max_team_size"]
    if mode not in {"team", "waves", "league"}:
        return jsonify({"error": "Mode de combat invalide."}), 400
    if mode == "team" and enemy_mode != "predefined":
        return jsonify({"error": "Équipe adverse invalide."}), 400
    region = BATTLE_DATA.get_region(region_id) if mode == "team" else None
    if mode == "team" and not region:
        return jsonify({"error": "Région invalide."}), 400
    if mode == "team" and region_id == "rocket" and not is_rocket_event_active():
        return jsonify({"error": "La région Rocket n'est disponible que pendant l'event Rocket."}), 400
    if not isinstance(names, list) or not names or len(names) > max_team_size:
        return jsonify({"error": f"Choisis entre 1 et {max_team_size} Pokémon."}), 400
    if any(not isinstance(name, str) for name in names) or len(set(names)) != len(names):
        return jsonify({"error": "La sélection contient un nom invalide ou un doublon."}), 400

    with get_cursor() as cur:
        cur.execute("""
            SELECT name, ivs, stats, image, attacks
            FROM new_captures
            WHERE user_id = %s AND name = ANY(%s)
        """, (discord_user["id"], names))
        owned_records = cur.fetchall()
    records_by_name = {record["name"]: record for record in owned_records}
    if len(records_by_name) != len(names):
        return jsonify({"error": "Un Pokémon sélectionné n'appartient pas à ta collection."}), 400

    player_team = [BATTLE_DATA.player_battler(records_by_name[name]) for name in names]
    if any(pokemon is None for pokemon in player_team):
        return jsonify({"error": "La sélection contient un Pokémon sans données de combat."}), 400

    if mode == "waves":
        wave = 1
        enemy_team = BATTLE_ENEMIES.random_wave_team(wave)
    elif mode == "league":
        with get_cursor() as cur:
            if is_league_champion(cur, discord_user["id"]):
                return jsonify({"error": "Tu es le Champion de la Ligue : tu ne peux pas le défier."}), 403
            available_at = league_available_at(cur, discord_user["id"])
            if available_at:
                return jsonify({"error": f"Tu pourras défier le champion à partir du {available_at.strftime('%d/%m à %H:%M')}."}), 429
            cur.execute("INSERT INTO league_attempts (user_id) VALUES (%s)", (discord_user["id"],))  # noté avant le combat
            enemy_team = league_champion_team(cur)
        wave = 0
    else:
        team_id = payload.get("team_id", "")
        trainer = next((team for team in region["teams"] if team["id"] == team_id), None)
        if not trainer:
            return jsonify({"error": "Équipe prédéfinie introuvable."}), 400
        enemy_team = BATTLE_ENEMIES.predefined_team(team_id, region_id=region_id)
        wave = 0
    if not enemy_team:
        return jsonify({"error": "Impossible de générer une équipe ennemie valide."}), 500

    state = BATTLE_ENGINE.create_battle(player_team, enemy_team, mode=mode, wave=wave)
    if mode == "team" and enemy_mode == "predefined":
        with open(os.path.join(BASE_DIR, "badges.json"), encoding="utf-8") as badges_file:
            badge_catalog = json.load(badges_file)
        badge = next((item for item in badge_catalog if item["name"] == trainer.get("badge")), None)
        if badge:
            state["badge_id"] = badge["id"]
            state["badge_name"] = badge["name"]
    if mode == "waves":
        state["wave_tier"] = BATTLE_ENEMIES.wave_info(wave)
    battle_id = secrets.token_urlsafe(24)
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO web_battles (id, user_id, state)
            VALUES (%s, %s, %s)
        """, (battle_id, discord_user["id"], psycopg2.extras.Json(state)))
    return jsonify({"battle_id": battle_id, "redirect": url_for("combat_view", battle_id=battle_id)})


@app.route("/api/battles/<battle_id>")
def get_battle(battle_id):
    discord_user = session.get("discord_user")
    if not discord_user:
        return jsonify({"error": "Authentification requise."}), 401
    with get_cursor() as cur:
        cur.execute("SELECT state FROM web_battles WHERE id = %s AND user_id = %s", (battle_id, discord_user["id"]))
        row = cur.fetchone()
    if not row:
        return jsonify({"error": "Combat introuvable."}), 404
    return jsonify(row["state"])


def normalize_evolution_data(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            value = None
    if isinstance(value, dict):
        return value
    return {"name": "pas evo", "file": "pas evo"}



def evo_for_record(record):
    """Évolution d'une capture ; les anciennes captures peuvent avoir « pas evo » alors que l'espèce évolue."""
    evo = normalize_evolution_data(record.get("evo"))
    if evo.get("name") in ("pas evo", "", None):
        species = BATTLE_DATA.find_owned_species(record)
        if species:
            evo = normalize_evolution_data(species.get("evo"))
    return evo

def award_trainer_xp(cur, user_id, pokemon_name, xp_gain=20):
    cur.execute("""
        SELECT name, current_xp, xp_evo, ivs, stats, image, type, attacks, evo
        FROM new_captures
        WHERE user_id = %s AND name = %s
        FOR UPDATE
    """, (user_id, pokemon_name))
    owned = cur.fetchone()
    if not owned:
        return None

    species = BATTLE_DATA.find_owned_species(owned)
    if not species:
        return None

    old_xp = int(owned.get("current_xp", 0) or 0)
    current_xp = old_xp + xp_gain
    current_ivs = owned.get("ivs") or {}
    current_stats = owned.get("stats") or {}
    next_evolution = evo_for_record(owned)
    evolution_name = next_evolution.get("name")
    owned_xp_evo = int(owned.get("xp_evo", -1) or -1)
    target_species = None
    max_bonus = False
    evolutions = 0
    if evolution_name and evolution_name != "pas evo" and owned_xp_evo > 0:
        # L'XP au-delà du seuil suit le Pokémon ; il peut enchaîner plusieurs évolutions dans le même gain.
        while evolution_name and evolution_name != "pas evo" and owned_xp_evo > 0 and current_xp >= owned_xp_evo:
            next_species = BATTLE_DATA.pokemon_by_id.get(normalize_name(evolution_name))
            if not next_species:
                break
            target_species = next_species
            evolutions += 1
            current_xp -= owned_xp_evo
            evolution_name = normalize_evolution_data(next_species.get("evo")).get("name")
            owned_xp_evo = int(next_species.get("xp_evo", -1) or -1)
        if target_species and (not evolution_name or evolution_name == "pas evo") and owned_xp_evo > 0 and current_xp >= owned_xp_evo:
            # Dernière forme sans évolution : même règle que le bonus maximum.
            current_xp = owned_xp_evo
            max_bonus = True
    elif owned_xp_evo > 0:
        # Sans évolution : current_xp == xp_evo marque le bonus déjà reçu, plus d'XP ensuite.
        if old_xp == owned_xp_evo:
            return f"{owned['name']} est déjà au maximum et ne gagne plus d'XP."
        if current_xp >= owned_xp_evo:
            current_xp = owned_xp_evo
            max_bonus = True

    ivs = {}
    stats = {}
    base_stats = target_species["base_stats"] if target_species else species["base_stats"]
    for stat, base_stat in base_stats.items():
        old_iv = max(0, min(31, int(current_ivs.get(stat, 0) or 0)))
        new_iv = min(31, old_iv + 4 * evolutions + (4 if max_bonus else 0))
        ivs[stat] = new_iv
        if target_species:
            stats[stat] = max(1, int(base_stat) + new_iv)
        else:
            old_stat = int(current_stats.get(stat, species["base_stats"][stat] + old_iv))
            stats[stat] = max(1, old_stat + new_iv - old_iv)

    new_name = owned["name"]
    image = owned.get("image", "")
    pokemon_type = owned.get("type", [])
    attacks = owned.get("attacks", [])
    xp_evo = owned.get("xp_evo", -1)
    evo = next_evolution
    if target_species:
        target_name = target_species["name"]
        cur.execute("""
            SELECT name FROM new_captures
            WHERE user_id = %s AND name LIKE %s || '%%'
        """, (user_id, target_name))
        existing_names = {
            row["name"] for row in cur.fetchall()
            if row["name"] == target_name
            or (row["name"].startswith(target_name) and row["name"][len(target_name):].isdigit())
        }
        new_name = target_name
        if new_name in existing_names:
            suffix = 2
            while f"{target_name}{suffix}" in existing_names:
                suffix += 1
            new_name = f"{target_name}{suffix}"
        image = target_species.get("image", image)
        pokemon_type = target_species.get("type", pokemon_type)
        attacks = target_species.get("attacks", attacks)
        xp_evo = target_species.get("xp_evo", -1)
        evo = normalize_evolution_data(target_species.get("evo"))

    cur.execute("""
        UPDATE new_captures
        SET name = %s, ivs = %s, stats = %s, image = %s, type = %s,
            attacks = %s, current_xp = %s, xp_evo = %s, evo = %s
        WHERE user_id = %s AND name = %s
    """, (
        new_name,
        psycopg2.extras.Json(ivs),
        psycopg2.extras.Json(stats),
        image,
        psycopg2.extras.Json(pokemon_type),
        psycopg2.extras.Json(attacks),
        current_xp,
        xp_evo,
        psycopg2.extras.Json(evo),
        user_id,
        owned["name"],
    ))
    if target_species:
        return f"{owned['name']} évolue en {target_species['name']} !"
    if max_bonus:
        return f"{new_name} atteint son maximum et gagne +4 IV !"
    return f"{new_name} gagne {xp_gain} XP et renforce ses IV."


@app.route("/api/battles/<battle_id>/turn", methods=["POST"])
def play_battle_turn(battle_id):
    discord_user = session.get("discord_user")
    if not discord_user:
        return jsonify({"error": "Authentification requise."}), 401
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Action de combat invalide."}), 400
    action = payload.get("action")
    if not isinstance(action, dict) or action.get("kind") not in {"move", "switch", "item"}:
        return jsonify({"error": "Action de combat invalide."}), 400
    if action["kind"] == "move" and not isinstance(action.get("move_id"), str):
        return jsonify({"error": "Attaque invalide."}), 400
    if action["kind"] == "item" and not isinstance(action.get("item_id"), str):
        return jsonify({"error": "Objet invalide."}), 400
    if action["kind"] == "switch":
        try:
            action["index"] = int(action.get("index"))
        except (TypeError, ValueError):
            return jsonify({"error": "Pokémon invalide."}), 400

    with get_cursor() as cur:
        cur.execute("""
            SELECT state FROM web_battles
            WHERE id = %s AND user_id = %s
            FOR UPDATE
        """, (battle_id, discord_user["id"]))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": "Combat introuvable."}), 404
        state = row["state"]
        try:
            BATTLE_ENGINE.play_turn(state, action)
            if state.get("mode") == "waves" and state.get("status") == "wave_complete":
                tier = BATTLE_ENEMIES.wave_info(state["wave"])
                if state["wave"] == tier["end"]:
                    if tier["reward_crocodollars"]:
                        cur.execute("""
                            INSERT INTO argent (user_id, balance)
                            VALUES (%s, %s)
                            ON CONFLICT (user_id)
                            DO UPDATE SET balance = argent.balance + EXCLUDED.balance
                        """, (discord_user["id"], tier["reward_crocodollars"]))
                    if tier["reward_xp"]:
                        for pokemon in state["player_team"]:
                            xp_message = award_trainer_xp(cur, discord_user["id"], pokemon["name"], tier["reward_xp"])
                            if xp_message:
                                state.setdefault("log", []).append({"text": xp_message, "kind": "system"})
                    state.setdefault("log", []).append({
                        "text": f"Palier {tier['name']} passé : +{tier['reward_crocodollars']} Croco Dollars et +{tier['reward_xp']} XP pour ton équipe !",
                        "kind": "system",
                    })
                if state["wave"] >= BATTLE_ENEMIES.final_wave():
                    state["status"] = "won"
                    state.setdefault("log", []).append({"text": "Tu as terminé toutes les vagues ! Bravo !", "kind": "result"})
                else:
                    enemy_team = BATTLE_ENEMIES.random_wave_team(state["wave"] + 1)
                    BATTLE_ENGINE.advance_wave(state, enemy_team)
            if state.get("mode") == "waves":
                state["wave_tier"] = BATTLE_ENEMIES.wave_info(state["wave"])
            if state.get("mode") == "league" and state.get("status") == "won" and not state.get("league_awarded"):
                # Le vainqueur remplace le champion : on fige son équipe telle qu'elle est en collection
                state["league_awarded"] = True
                cur.execute("""
                    SELECT name, ivs, stats, image, type, attacks
                    FROM new_captures
                    WHERE user_id = %s AND name = ANY(%s)
                """, (discord_user["id"], [pokemon["name"] for pokemon in state["player_team"]]))
                champion_team = [dict(record) for record in cur.fetchall()]
                pay_league_champion_daily(cur)  # l'ancien champion touche ce qu'il a gagné jusqu'à aujourd'hui
                cur.execute("""
                    INSERT INTO league_champion (id, player_id, team, won_at, last_paid_on)
                    VALUES (1, %s, %s, NOW(), CURRENT_DATE)
                    ON CONFLICT (id) DO UPDATE
                    SET player_id = EXCLUDED.player_id, team = EXCLUDED.team,
                        won_at = EXCLUDED.won_at, last_paid_on = EXCLUDED.last_paid_on
                """, (discord_user["id"], psycopg2.extras.Json(champion_team)))
                state.setdefault("log", []).append({
                    "text": "Tu deviens le nouveau Champion de la Ligue !",
                    "kind": "result",
                })
            if state.get("status") == "won" and state.get("badge_id") and not state.get("badge_awarded"):
                cur.execute("""
                    INSERT INTO badges (user_id, badge_id)
                    VALUES (%s, %s)
                    ON CONFLICT DO NOTHING
                    RETURNING badge_id
                """, (discord_user["id"], state["badge_id"]))
                awarded_badge = cur.fetchone()
                state["badge_awarded"] = True
                reward = 500 if awarded_badge else 20
                cur.execute("""
                    INSERT INTO argent (user_id, balance)
                    VALUES (%s, %s)
                    ON CONFLICT (user_id)
                    DO UPDATE SET balance = argent.balance + EXCLUDED.balance
                """, (discord_user["id"], reward))
                for pokemon in state["player_team"]:
                    xp_message = award_trainer_xp(cur, discord_user["id"], pokemon["name"])
                    if xp_message:
                        state.setdefault("log", []).append({"text": xp_message, "kind": "system"})
                state.setdefault("log", []).append({
                    "text": (
                        f"Tu obtiens le {state['badge_name']} et gagnes {reward} Croco Dollars !"
                        if awarded_badge
                        else f"Tu possèdes déjà le {state['badge_name']} et gagnes {reward} Croco Dollars !"
                    ),
                    "kind": "system",
                })
        except ValueError as error:
            return jsonify({"error": str(error)}), 400
        cur.execute("""
            UPDATE web_battles SET state = %s, updated_at = NOW()
            WHERE id = %s AND user_id = %s
        """, (psycopg2.extras.Json(state), battle_id, discord_user["id"]))
    return jsonify(state)


@app.route("/api/battles/<battle_id>/next-wave", methods=["POST"])
def next_battle_wave(battle_id):
    discord_user = session.get("discord_user")
    if not discord_user:
        return jsonify({"error": "Authentification requise."}), 401
    with get_cursor() as cur:
        cur.execute("""
            SELECT state FROM web_battles
            WHERE id = %s AND user_id = %s
            FOR UPDATE
        """, (battle_id, discord_user["id"]))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": "Combat introuvable."}), 404
        state = row["state"]
        enemy_team = BATTLE_ENEMIES.random_wave_team(state.get("wave", 0) + 1)
        try:
            BATTLE_ENGINE.advance_wave(state, enemy_team)
        except ValueError as error:
            return jsonify({"error": str(error)}), 400
        state["wave_tier"] = BATTLE_ENEMIES.wave_info(state["wave"])
        cur.execute("""
            UPDATE web_battles SET state = %s, updated_at = NOW()
            WHERE id = %s AND user_id = %s
        """, (psycopg2.extras.Json(state), battle_id, discord_user["id"]))
    return jsonify(state)


@app.route("/quiz")
def quiz():
    discord_user = session.get("discord_user")
    if not discord_user:
        return redirect(url_for("connexion"))

    if not claim_quiz_today(discord_user["id"]):
        return render_template(
            "quiz.html",
            discord_user=discord_user,
            locked=True,
            reset_at=quiz_next_reset().strftime("%H:%M"),
        )
    quiz_question = choose_quiz_question()
    challenge_id = secrets.token_urlsafe(24)
    # La récompense n'est tirée qu'à la bonne réponse : rien d'utile dans le cookie
    session["quiz_challenge"] = {
        "id": challenge_id,
        "answer_digest": quiz_answer_digest(challenge_id, quiz_question["answer"]),
    }
    question = {
        "question": quiz_question["question"],
        "options": quiz_question["options"],
    }
    return render_template(
        "quiz.html",
        discord_user=discord_user,
        question=question,
        challenge_id=challenge_id,
    )


@app.route("/quiz/repondre", methods=["POST"])
def quiz_answer():
    if not session.get("discord_user"):
        return jsonify({"message": "Connecte-toi pour jouer."}), 401

    payload = request.get_json(silent=True)
    challenge = session.get("quiz_challenge")
    if (
        not isinstance(payload, dict)
        or not isinstance(challenge, dict)
        or payload.get("challenge_id") != challenge.get("id")
        or not isinstance(payload.get("answer"), str)
    ):
        return jsonify({"message": "Cette question n'est plus active. Recharge le quiz."}), 409

    # Un défi n'a qu'une tentative, même si le cookie de session est restauré par le client
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO quiz_used_challenges (challenge_id) VALUES (%s)
            ON CONFLICT DO NOTHING
            RETURNING challenge_id
        """, (challenge["id"],))
        if cur.fetchone() is None:
            session.pop("quiz_challenge", None)
            return jsonify({"message": "Cette question n'est plus active. Recharge le quiz."}), 409

    submitted_digest = quiz_answer_digest(challenge["id"], payload["answer"])
    if not hmac.compare_digest(submitted_digest, challenge["answer_digest"]):
        session.pop("quiz_challenge", None)
        return jsonify({
            "correct": False,
            "message": "Mauvaise réponse. Tu ne peux plus répondre à cette question.",
        })

    reward = choose_random_pokemon_reward()
    user_id = session["discord_user"]["id"]
    pokemon_name = reward["name"]
    with get_cursor() as cur:
        cur.execute("""
            SELECT name, ivs, stats
            FROM new_captures
            WHERE user_id = %s AND name LIKE %s || '%%'
            ORDER BY CASE WHEN name = %s THEN 0 ELSE 1 END, name
            FOR UPDATE
        """, (user_id, pokemon_name, pokemon_name))
        candidates = cur.fetchall()
        owned_pokemon = next((row for row in candidates if (
            row["name"] == pokemon_name
            or (
                row["name"].startswith(pokemon_name)
                and row["name"][len(pokemon_name):].isdigit()
            )
        )), None)

        if owned_pokemon:
            current_ivs = owned_pokemon["ivs"] or {}
            current_stats = owned_pokemon["stats"] or {}
            improved_ivs = {}
            improved_stats = {}
            total_iv_gain = 0

            for stat, base_value in reward["stats"].items():
                old_iv = int(current_ivs.get(stat, 0) or 0)
                new_iv = min(31, old_iv + 4)
                iv_gain = new_iv - old_iv
                current_stat = int(current_stats.get(stat, base_value + old_iv))
                improved_ivs[stat] = new_iv
                improved_stats[stat] = current_stat + iv_gain
                total_iv_gain += iv_gain

            cur.execute("""
                UPDATE new_captures
                SET ivs = %s, stats = %s
                WHERE user_id = %s AND name = %s
            """, (
                psycopg2.extras.Json(improved_ivs),
                psycopg2.extras.Json(improved_stats),
                user_id,
                owned_pokemon["name"],
            ))
            final_name = owned_pokemon["name"]
            message = (
                f"Les IV de {final_name} sont déjà au maximum."
                if total_iv_gain == 0
                else f"{final_name} gagne +{total_iv_gain} IV au total !"
            )
        else:
            cur.execute("""
                SELECT COUNT(*) AS total
                FROM new_captures
                WHERE user_id = %s AND name LIKE %s || '%%'
            """, (user_id, pokemon_name))
            existing_count = cur.fetchone()["total"]
            final_name = pokemon_name if existing_count == 0 else f"{pokemon_name}{existing_count + 1}"
            evo = reward.get("evo", {"name": "pas evo", "file": "pas evo"})
            initial_ivs = {
                stat: secrets.randbelow(32)
                for stat in reward["stats"]
            }
            initial_stats = {
                stat: int(base_value) + initial_ivs[stat]
                for stat, base_value in reward["stats"].items()
            }
            cur.execute("""
                INSERT INTO new_captures
                    (user_id, name, ivs, stats, image, type, attacks, current_xp, xp_evo, evo)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (
                user_id,
                final_name,
                psycopg2.extras.Json(initial_ivs),
                psycopg2.extras.Json(initial_stats),
                reward.get("image", ""),
                psycopg2.extras.Json(reward.get("type", [])),
                psycopg2.extras.Json(reward.get("attacks", [])),
                reward.get("current_xp", 0),
                reward.get("xp_evo", 0),
                psycopg2.extras.Json(evo),
            ))
            message = f"{final_name} a rejoint ta collection !"

    session.pop("quiz_challenge", None)
    return jsonify({
        "correct": True,
        "message": message,
        "pokemon": {"name": final_name, "image": reward.get("image", "")},
    })


@app.route("/connexion/discord")
def discord_login():
    if not all((DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET, DISCORD_REDIRECT_URI)):
        return redirect(url_for("connexion", error="not_configured"))

    state = secrets.token_urlsafe(32)
    session["discord_oauth_state"] = state
    params = {
        "client_id": DISCORD_CLIENT_ID,
        "redirect_uri": DISCORD_REDIRECT_URI,
        "response_type": "code",
        "scope": "identify",
        "state": state,
    }
    return redirect(f"https://discord.com/oauth2/authorize?{urlencode(params)}")


@app.route("/connexion/discord/callback")
def discord_callback():
    if request.args.get("error"):
        session.pop("discord_oauth_state", None)
        return redirect(url_for("connexion", error="cancelled"))

    expected_state = session.pop("discord_oauth_state", None)
    returned_state = request.args.get("state", "")
    if not expected_state or not secrets.compare_digest(expected_state, returned_state):
        return redirect(url_for("connexion", error="invalid_state"))

    code = request.args.get("code")
    if not code or not all((DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET, DISCORD_REDIRECT_URI)):
        return redirect(url_for("connexion", error="oauth_failed"))

    try:
        token_response = requests.post(
            f"{DISCORD_API_BASE}/oauth2/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": DISCORD_REDIRECT_URI,
            },
            auth=(DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET),
            timeout=10,
        )
        token_response.raise_for_status()
        token_payload = token_response.json()
        if not isinstance(token_payload, dict):
            raise ValueError("Discord returned an invalid token response")
        access_token = token_payload.get("access_token")
        if not access_token:
            raise ValueError("Discord did not return an access token")

        user_response = requests.get(
            f"{DISCORD_API_BASE}/users/@me",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=10,
        )
        user_response.raise_for_status()
        profile = user_response.json()
        if not isinstance(profile, dict):
            raise ValueError("Discord returned an invalid user profile")
        discord_id = str(profile.get("id", ""))
        if not discord_id.isascii() or not discord_id.isdigit():
            raise ValueError("Discord returned an invalid user ID")
    except (requests.RequestException, ValueError, TypeError):
        return redirect(url_for("connexion", error="oauth_failed"))

    session.clear()
    session.permanent = True
    session["discord_user"] = {
        "id": discord_id,
        "name": profile.get("global_name") or profile.get("username") or discord_id,
    }
    return redirect(url_for("compte"))


@app.route("/deconnexion")
def deconnexion():
    session.clear()
    return redirect(url_for("index"))


@app.route("/images/gif/<path:filename>")
def pokemon_gif(filename):
    """Sert les gif de Pokémon depuis le dossier images/gif  (à côté de app.py)."""
    return send_from_directory(IMAGES_GIF_DIR, filename)


@app.route("/images/coin.png")
def coin_image():
    return send_from_directory(os.path.join(BASE_DIR, "images"), "coin.png")


@app.route("/images/badges/<path:filename>")
def badge_image(filename):
    return send_from_directory(os.path.join(BASE_DIR, "images", "badges"), filename)


def require_login():
    """Renvoie une réponse 401 si personne n'est connecté, sinon None."""
    if not session.get("discord_user"):
        return jsonify({"error": "Authentification requise."}), 401
    return None


@app.route("/api/collections")
def list_collections():
    """
    Retourne, en un seul appel, la collection complète de chaque dresseur.
    Format : [{ "user_id": "...", "pokemons": [...] }, ...]
    Les dresseurs sont triés par taille de collection décroissante.
    """
    if (err := require_login()):
        return err
    with get_cursor() as cur:
        cur.execute("""
            SELECT user_id, name, ivs, stats, image, type, attacks, current_xp, xp_evo, evo, captured_at
            FROM new_captures
            ORDER BY user_id, captured_at DESC, name ASC
        """)
        rows = cur.fetchall()
    for row in rows:
        row["evo"] = evo_for_record(row)

    grouped = {}
    for row in rows:
        user_id = row.pop("user_id")
        grouped.setdefault(user_id, []).append(row)

    collections = [
        {
            "user_id": user_id,
            "display_name": get_display_name(user_id),
            "pokemons": pokemons,
        }
        for user_id, pokemons in grouped.items()
    ]
    collections.sort(key=lambda c: len(c["pokemons"]), reverse=True)

    return jsonify(collections)


@app.route("/api/trainers")
def list_trainers():
    """Retourne chaque dresseur (user_id) présent dans la table, avec son nombre de Pokémon."""
    if (err := require_login()):
        return err
    with get_cursor() as cur:
        cur.execute("""
            SELECT user_id, COUNT(*) AS total
            FROM new_captures
            GROUP BY user_id
            ORDER BY total DESC
        """)
        rows = cur.fetchall()
    return jsonify(rows)


@app.route("/api/trainers/<user_id>/pokemons")
def list_pokemons(user_id):
    """Retourne la collection complète d'un dresseur, du Pokémon le plus récent au plus ancien."""
    if (err := require_login()):
        return err
    with get_cursor() as cur:
        cur.execute("""
            SELECT name, ivs, stats, image, type, attacks, current_xp, xp_evo, evo, captured_at
            FROM new_captures
            WHERE user_id = %s
            ORDER BY captured_at DESC, name ASC
        """, (str(user_id),))
        rows = cur.fetchall()
    for row in rows:
        row["evo"] = evo_for_record(row)
    return jsonify(rows)


@app.route("/api/me/pokemons")
def list_my_pokemons():
    discord_user = session.get("discord_user")
    if not discord_user:
        return jsonify({"error": "Authentification requise"}), 401

    with get_cursor() as cur:
        cur.execute("""
            SELECT name, ivs, stats, image, type, attacks, current_xp, xp_evo, evo, captured_at
            FROM new_captures
            WHERE user_id = %s
            ORDER BY captured_at DESC, name ASC
        """, (discord_user["id"],))
        rows = cur.fetchall()
    for row in rows:
        row["evo"] = evo_for_record(row)
    return jsonify(rows)


@app.route("/api/search")
def search_pokemon():
    """Recherche un Pokémon par nom, tous dresseurs confondus (utile pour retrouver qui a quoi)."""
    if (err := require_login()):
        return err
    query = request.args.get("q", "").strip()
    if not query:
        return jsonify([])
    with get_cursor() as cur:
        cur.execute("""
            SELECT user_id, name, ivs, stats, image, type, attacks, current_xp, xp_evo, evo
            FROM new_captures
            WHERE name ILIKE %s
            ORDER BY name ASC
        """, (f"%{query}%",))
        rows = cur.fetchall()
    for row in rows:
        row["evo"] = evo_for_record(row)
    return jsonify(rows)



if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    # Debug (console Werkzeug = exécution de code) désactivé sauf FLASK_DEBUG=1 explicite
    app.run(host="0.0.0.0", port=port, debug=os.getenv("FLASK_DEBUG", "").lower() in {"1", "true", "yes"})