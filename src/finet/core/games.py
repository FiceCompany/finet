"""Favourite games: the built-in catalogue, limits and validation.

The catalogue is a plain list of well-known Steam titles.  Catalogue entries
travel between peers as a name only; *custom* games (typed by the user) may also
carry a tiny banner.  Everything received from a peer is re-validated with
``clean_games`` because another client may not enforce any of these limits.
"""
from __future__ import annotations

import base64
import unicodedata
from typing import Any, Dict, List, Optional

MAX_FAVORITE_GAMES = 15
#: Mini banner size in pixels (kept tiny: it rides along with the profile).
GAME_BANNER_WIDTH = 128
GAME_BANNER_HEIGHT = 48
#: Upper bound for a base64 banner; larger values from peers are dropped.
GAME_BANNER_MAX_B64 = 12_000

CATALOG: tuple[str, ...] = (
    # Indie / cult favourites
    "The Binding of Isaac: Rebirth", "Deltarune", "Undertale", "Hollow Knight", "Hollow Knight: Silksong",
    "Celeste", "Terraria", "Stardew Valley", "OMORI", "Cult of the Lamb", "Pizza Tower", "ULTRAKILL",
    "Hotline Miami", "Hotline Miami 2: Wrong Number", "Katana ZERO", "Hades", "Hades II", "Dead Cells",
    "Cuphead", "Slay the Spire", "Vampire Survivors", "Balatro", "Brotato", "Dave the Diver", "Inscryption",
    "Return of the Obra Dinn", "The Stanley Parable", "Doki Doki Literature Club!", "Super Meat Boy",
    "Ori and the Will of the Wisps", "Ori and the Blind Forest", "Disco Elysium", "Geometry Dash", "osu!",
    "Muse Dash", "Untitled Goose Game", "Human: Fall Flat", "Goat Simulator",
    "Slime Rancher", "Risk of Rain 2", "Enter the Gungeon", "Noita", "Spelunky 2", "Shovel Knight: Treasure Trove",
    # Horror / co-op
    "Five Nights at Freddy's", "Five Nights at Freddy's 2", "Five Nights at Freddy's: Security Breach",
    "Poppy Playtime", "Bendy and the Ink Machine", "Little Nightmares", "Little Nightmares II", "Outlast",
    "Amnesia: The Bunker", "Dead Space", "Alan Wake 2", "Silent Hill 2", "Resident Evil 2", "Resident Evil 4",
    "Phasmophobia", "Lethal Company", "Content Warning", "Among Us", "Fall Guys", "Overcooked! 2",
    "It Takes Two", "Left 4 Dead 2", "Payday 2", "PAYDAY 3", "Deep Rock Galactic", "Helldivers 2",
    "Sea of Thieves", "Pummel Party", "Gang Beasts", "Ready or Not", "Dead by Daylight", "Project Zomboid",
    # Shooters / competitive
    "Counter-Strike 2", "Dota 2", "Team Fortress 2", "Apex Legends", "PUBG: BATTLEGROUNDS", "Rocket League",
    "Overwatch 2", "Tom Clancy's Rainbow Six Siege", "Battlefield 1", "Battlefield 2042", "Call of Duty",
    "Destiny 2", "Warframe", "Brawlhalla", "Team Fortress Classic", "Quake Live", "DOOM Eternal", "DOOM (2016)",
    "Half-Life", "Half-Life 2", "Half-Life: Alyx", "Portal", "Portal 2", "Borderlands 2", "Borderlands 3",
    "Tiny Tina's Wonderlands", "Metro Exodus", "Atomic Heart", "S.T.A.L.K.E.R. 2: Heart of Chornobyl",
    # RPG / action
    "The Witcher 3: Wild Hunt", "Cyberpunk 2077", "The Elder Scrolls V: Skyrim Special Edition",
    "Fallout 4", "Fallout: New Vegas", "Fallout 76", "Starfield", "Baldur's Gate 3", "Divinity: Original Sin 2",
    "Elden Ring", "Dark Souls III", "Dark Souls: Remastered", "Sekiro: Shadows Die Twice", "Lies of P",
    "Black Myth: Wukong", "Monster Hunter: World", "Monster Hunter Wilds", "Hogwarts Legacy",
    "Persona 5 Royal", "Persona 4 Golden", "NieR:Automata", "Devil May Cry 5", "Bayonetta", "Mass Effect Legendary Edition",
    "Dragon Age: Inquisition", "Path of Exile", "Path of Exile 2", "Diablo IV", "Grim Dawn", "Torchlight II",
    "Dying Light 2 Stay Human", "Dying Light", "Red Dead Redemption 2", "Grand Theft Auto V", "Mafia: Definitive Edition",
    "Assassin's Creed Odyssey", "Assassin's Creed Valhalla", "God of War", "Marvel's Spider-Man Remastered",
    "Horizon Zero Dawn", "Death Stranding", "Kingdom Come: Deliverance", "Pathologic 2",
    # Survival / sandbox
    "Rust", "ARK: Survival Evolved", "Valheim", "Subnautica", "Subnautica: Below Zero", "The Forest",
    "Sons Of The Forest", "Raft", "Don't Starve Together", "7 Days to Die", "No Man's Sky", "Palworld",
    "Garry's Mod", "Satisfactory", "Factorio", "RimWorld", "Oxygen Not Included",
    "Core Keeper", "Grounded", "Green Hell", "V Rising", "Enshrouded", "Space Engineers", "Kerbal Space Program",
    # Strategy / simulation
    "Civilization VI", "Stellaris", "Hearts of Iron IV", "Europa Universalis IV", "Crusader Kings III",
    "Total War: WARHAMMER III", "XCOM 2", "Age of Empires II: Definitive Edition", "StarCraft II",
    "Cities: Skylines", "Planet Zoo", "Planet Coaster", "The Sims 4", "Euro Truck Simulator 2",
    "American Truck Simulator", "Farming Simulator 22", "BeamNG.drive", "Assetto Corsa", "Forza Horizon 5",
    "Trackmania", "Need for Speed Heat", "EA SPORTS FC 25", "Football Manager 2024", "Cossacks 3",
    # VR / misc
    "VRChat", "Beat Saber", "Gorilla Tag",
)


def _key(name: object) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(name or "")).casefold().split())


_BY_KEY: Dict[str, str] = {_key(n): n for n in CATALOG}


def catalog_names() -> List[str]:
    """Catalogue titles sorted alphabetically, without duplicates."""
    return sorted(set(CATALOG), key=str.casefold)


def find_catalog(name: object) -> Optional[str]:
    """The canonical catalogue spelling of ``name``, or ``None``."""
    return _BY_KEY.get(_key(name))


def _valid_banner(data: object) -> str:
    text = str(data or "").strip()
    if not text or len(text) > GAME_BANNER_MAX_B64:
        return ""
    try:
        raw = base64.b64decode(text, validate=True)
    except Exception:  # noqa: BLE001 - garbage from a peer is simply dropped
        return ""
    if raw[:3] == b"\xff\xd8\xff" or raw[:8] == b"\x89PNG\r\n\x1a\n":
        return text
    return ""


def clean_games(value: Any) -> List[Dict[str, Any]]:
    """Validate a favourite-games list (own or received from a peer).

    Invalid, duplicate and blacklisted entries are dropped, the list is cut to
    ``MAX_FAVORITE_GAMES`` and the ``custom`` flag is recomputed locally — it is
    never trusted from the wire.
    """
    from finet.core.gamefilter import validate_game_name

    cleaned: List[Dict[str, Any]] = []
    if not isinstance(value, (list, tuple)):
        return cleaned
    seen: set[str] = set()
    for item in value:
        if len(cleaned) >= MAX_FAVORITE_GAMES:
            break
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict):
            continue
        name, error, custom = validate_game_name(item.get("name"))
        if error:
            continue
        key = _key(name)
        if key in seen:
            continue
        seen.add(key)
        banner = _valid_banner(item.get("banner")) if custom else ""
        cleaned.append({"name": name, "custom": custom, "banner": banner})
    return cleaned
