"""Génération contrôlée des équipes adverses."""

import random


class EnemyGenerator:
    def __init__(self, data, rng=None):
        self.data = data
        self.config = data.config["enemy_generation"]
        self.rng = rng or random.Random()
        self.normal_pokemon = [
            pokemon for pokemon in data.pokemon
            if not pokemon["name"].lower().endswith("_shiny")
        ]

    def _tier_for_wave(self, wave):
        tiers = self.config["wave_tiers"]
        return next(
            (tier for tier in tiers if tier["waves"][0] <= wave <= tier["waves"][1]),
            tiers[-1],
        )

    def final_wave(self):
        return self.config["wave_tiers"][-1]["waves"][1]

    def wave_info(self, wave):
        wave = max(1, int(wave))
        tier = self._tier_for_wave(wave)
        start, end = tier["waves"]
        return {
            "name": tier["name"],
            "start": start,
            "end": end,
            "wave": wave,
            "capped": wave > end,
            "reward_crocodollars": tier.get("reward_crocodollars", 0),
            "reward_xp": tier.get("reward_xp", 0),
        }

    def _generate(self, pool, team_size, iv_min, iv_max, shiny_odds=None):
        team_size = max(1, min(int(team_size), len(pool)))
        selected = self.rng.sample(pool, team_size)
        battlers = []
        for pokemon in selected:
            shiny = None
            if shiny_odds and self.rng.random() < 1 / shiny_odds:
                shiny = self.data.pokemon_by_id.get(self.data_name_id(pokemon["name"] + "_shiny"))
            battler = self.data.enemy_battler(shiny or pokemon, iv_min, iv_max)
            if shiny:
                battler["name"] = pokemon["name"]  # garde le nom sans le suffixe _shiny
            battlers.append(battler)
        return battlers

    def random_team(self, team_size, difficulty="team"):
        if not self.normal_pokemon:
            return []
        if difficulty == "team":
            params = self.config["team_mode"]
            return self._generate(
                self.normal_pokemon,
                team_size,
                params["iv_min"],
                params["iv_max"],
            )

        wave = max(1, int(difficulty))
        tier = self._tier_for_wave(wave)
        pool = [
            pokemon for pokemon in self.normal_pokemon
            if tier["base_stat_min"] <= sum(pokemon["base_stats"].values()) <= tier["base_stat_max"]
        ]
        if len(pool) < team_size:
            pool = sorted(
                self.normal_pokemon,
                key=lambda pokemon: abs(sum(pokemon["base_stats"].values()) - (tier["base_stat_min"] + tier["base_stat_max"]) / 2),
            )[:max(team_size, min(60, len(self.normal_pokemon)))]
        progression = self.config["wave_iv_progression"]
        iv_min = progression["minimum_start"] + (
            wave // progression["every_waves"]
        ) * progression["minimum_gain"]
        iv_min = min(progression["maximum"], iv_min)
        return self._generate(
            pool,
            team_size,
            iv_min,
            progression["maximum"],
            shiny_odds=self.config["wave_shiny_odds"],
        )

    def random_wave_team(self, wave):
        team_size = self._tier_for_wave(wave)["team_size"]
        return self.random_team(team_size, difficulty=wave)

    def predefined_team(self, team_id, iv_min=None, iv_max=None, region_id=None):
        region = self.data.get_region(region_id) if region_id else None
        teams = region["teams"] if region else self.data.teams
        definition = next((team for team in teams if team["id"] == team_id), None)
        if not definition:
            return []
        return self.definition_team(definition, iv_min, iv_max)

    def definition_team(self, definition, iv_min=None, iv_max=None):
        params = self.config["team_mode"]
        output = []
        for member in definition["pokemon"]:
            pokemon = self.data.pokemon_by_id.get(self.data_name_id(member["name"]))
            if not pokemon:
                continue
            output.append(self.data.enemy_battler(
                pokemon,
                params["iv_min"] if iv_min is None else iv_min,
                params["iv_max"] if iv_max is None else iv_max,
                member,
            ))
        return output

    def random_region_team(self, region_id, team_size):
        region = self.data.get_region(region_id)
        if not region:
            return []
        members_by_name = {}
        for definition in region["teams"]:
            for member in definition["pokemon"]:
                members_by_name.setdefault(self.data_name_id(member["name"]), member)
        members = list(members_by_name.values())
        if not members:
            return []
        selected = self.rng.sample(members, min(max(1, int(team_size)), len(members)))
        params = self.config["team_mode"]
        output = []
        for member in selected:
            pokemon = self.data.pokemon_by_id.get(self.data_name_id(member["name"]))
            if pokemon:
                output.append(self.data.enemy_battler(
                    pokemon,
                    params["iv_min"],
                    params["iv_max"],
                    member,
                ))
        return output

    @staticmethod
    def data_name_id(name):
        from .data import normalize_name
        return normalize_name(name)