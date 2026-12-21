import unittest

from battle.data import BattleData
from battle.enemy import EnemyGenerator
from battle.engine import BattleEngine


class FixedRandom:
    def __init__(self, value=0.99):
        self.value = value

    def random(self):
        return self.value

    def uniform(self, low, high):
        return high

    def randint(self, low, high):
        return low

    def choice(self, values):
        return values[0]

    def sample(self, values, count):
        return list(values[:count])


class BattleEngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = BattleData()

    def setUp(self):
        self.rng = FixedRandom()
        self.engine = BattleEngine(self.data, rng=self.rng)
        self.generator = EnemyGenerator(self.data, rng=self.rng)

    def pokemon(self, name):
        return self.data.enemy_battler(self.data.pokemon_by_id[name.lower()], 0, 0)

    @staticmethod
    def move(
        move_id="test", attack_type="normal", power=40, category="physique",
        accuracy=100, effect=None, effect_chance=0,
    ):
        return {
            "id": move_id,
            "name": move_id,
            "type": attack_type,
            "power": power,
            "category": category,
            "accuracy": accuracy,
            "effect": effect,
            "effect_chance": effect_chance,
        }

    def test_catalog_has_local_gifs_and_resolvable_attacks(self):
        self.assertEqual(len(self.data.pokemon), 1296)
        self.assertTrue(all(pokemon["gif_url"] for pokemon in self.data.pokemon))
        move_ids = set(self.data.attacks)
        for pokemon in self.data.pokemon:
            self.assertTrue(set(pokemon["move_ids"]).issubset(move_ids))

    def test_pokemon_without_valid_moves_gets_repeatable_fallback(self):
        moves = self.data.get_moves_for_pokemon({"move_ids": []})
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0]["name"], "Lutte")
        self.assertNotIn("pp", moves[0])
        self.assertNotIn("max_pp", moves[0])

    def test_double_type_effectiveness_and_immunity(self):
        self.assertEqual(self.engine.type_effectiveness("eau", ["feu", "sol"]), 4)
        self.assertEqual(self.engine.type_effectiveness("electrik", ["eau", "vol"]), 4)
        self.assertEqual(self.engine.type_effectiveness("electrik", ["sol"]), 0)
        self.assertEqual(self.engine.type_effectiveness("feu", ["eau"]), 0.5)

    def test_damage_applies_stab_and_critical(self):
        attacker = self.pokemon("pikachu")
        defender = self.pokemon("carapuce")
        move = self.move(attack_type="electrik", category="special")
        self.rng.value = 0
        result = self.engine.calculate_damage(attacker, defender, move)
        self.assertTrue(result["stab"])
        self.assertTrue(result["critical"])
        self.assertGreater(result["damage"], 0)

    def test_battlers_have_no_level_and_stats_are_base_plus_iv(self):
        ivs = {stat: 12 for stat in ("hp", "attack", "defense", "special_attack", "special_defense", "speed")}
        player = self.data.player_battler({"name": "Pikachu", "ivs": ivs, "stats": {}})
        species = self.data.pokemon_by_id["pikachu"]
        self.assertNotIn("level", player)
        for stat, base in species["base_stats"].items():
            self.assertEqual(player["stats"][stat], base + 12)

    def test_accuracy_miss_does_not_inflict_damage(self):
        attacker = self.pokemon("pikachu")
        defender = self.pokemon("carapuce")
        attacker["stats"]["speed"] = 10000
        move = self.move(accuracy=0)
        attacker["moves"] = [move]
        state = self.engine.create_battle([attacker], [defender])
        old_hp = defender["hp"]
        self.engine.play_turn(state, {"kind": "move", "move_id": move["id"]})
        self.assertEqual(defender["hp"], old_hp)
        self.assertTrue(any(entry["kind"] == "miss" for entry in state["log"]))

    def test_poison_and_burn_residual_damage(self):
        pokemon = self.pokemon("pikachu")
        state = self.engine.create_battle([pokemon], [self.pokemon("carapuce")])
        for status in ("poison", "burn"):
            pokemon["status"] = status
            old_hp = pokemon["hp"]
            self.engine._apply_residual(state, "player")
            self.assertLess(pokemon["hp"], old_hp)

    def test_burn_chance_residual_and_halved_attack(self):
        target = self.pokemon("pikachu")
        state = self.engine.create_battle([self.pokemon("carapuce")], [target])
        move = self.move(power=0, category="statut", effect="burn", effect_chance=30)

        self.rng.value = 0.5  # 50 >= 30 : la brûlure ne passe pas
        self.assertFalse(self.engine.statuses.try_inflict(target, move, state))
        self.assertIsNone(target.get("status"))
        self.rng.value = 0.1  # 10 < 30 : elle passe
        self.assertTrue(self.engine.statuses.try_inflict(target, move, state))
        self.assertEqual(target["status"], "burn")

        old_hp = target["hp"]
        self.engine._apply_residual(state, "enemy")
        self.assertEqual(old_hp - target["hp"], max(1, target["max_hp"] // 16))

        self.rng.value = 0.99  # pas de coup critique
        defender = self.pokemon("carapuce")
        physical = self.move(power=80)
        burned = self.engine.calculate_damage(target, defender, physical)["damage"]
        target["status"] = None
        healthy = self.engine.calculate_damage(target, defender, physical)["damage"]
        self.assertLess(burned, healthy)
        self.assertAlmostEqual(burned / healthy, 0.5, delta=0.1)

    def test_probas_effect_is_read_as_probability(self):
        # indépendant des valeurs remplies à la main : probas_effect 1 = 100 %, 0.3 = 30 %
        import json
        from battle.data import PROJECT_DIR, normalize_name
        records = json.loads((PROJECT_DIR / "ATTACK" / "attack_data.json").read_text(encoding="utf-8"))
        for record in records:
            chance = record.get("probas_effect")
            if chance is not None and chance <= 1:
                loaded = self.data.attacks[self.data._resolve_attack_id(record["name"])]
                if normalize_name(loaded["name"]) == normalize_name(record["name"]):
                    self.assertEqual(loaded["effect_chance"], int(chance * 100), record["name"])

    def test_burn_immunity_for_fire_type_and_fire_immune_pokemon(self):
        fire = self.pokemon("salameche")
        water = self.pokemon("carapuce")
        state = self.engine.create_battle([fire], [water])
        self.assertFalse(self.engine.statuses.apply(fire, "burn", state))
        self.assertIsNone(fire.get("status"))

        chart = self.data.config["effectiveness"]["feu"]
        old = chart["eau"]
        self.addCleanup(chart.__setitem__, "eau", old)
        chart["eau"] = 0  # simule un type immunisé au feu
        self.assertFalse(self.engine.statuses.apply(water, "burn", state))
        chart["eau"] = old
        self.assertTrue(self.engine.statuses.apply(water, "burn", state))

    def test_sleep_duration_and_paralysis_speed(self):
        pokemon = self.pokemon("pikachu")
        state = self.engine.create_battle([pokemon], [self.pokemon("carapuce")])
        self.assertTrue(self.engine.statuses.apply(pokemon, "sleep", state))
        self.rng.value = 0.0  # tour 1 : dort même avec le meilleur tirage
        self.assertFalse(self.engine._can_act(pokemon, state))
        self.rng.value = 0.4  # tour 2 : 0.4 >= 1/3, dort encore
        self.assertFalse(self.engine._can_act(pokemon, state))
        self.rng.value = 0.6  # tour 3 : 0.6 >= 0.5, dort encore
        self.assertFalse(self.engine._can_act(pokemon, state))
        self.rng.value = 0.99  # tour 4 : réveil garanti
        self.assertTrue(self.engine._can_act(pokemon, state))
        self.assertIsNone(pokemon["status"])

        self.engine.statuses.apply(pokemon, "sleep", state)
        self.rng.value = 0.0
        self.assertFalse(self.engine._can_act(pokemon, state))
        self.rng.value = 0.3  # tour 2 : 0.3 < 1/3, réveil
        self.assertTrue(self.engine._can_act(pokemon, state))
        self.assertIsNone(pokemon["status"])

        base_speed = self.engine.effective_stat(pokemon, "speed")
        pokemon["status"] = "paralysis"
        self.assertEqual(self.engine.effective_stat(pokemon, "speed"), base_speed // 4)

    def test_buff_targets_user_and_debuff_targets_target(self):
        user, target = self.pokemon("pikachu"), self.pokemon("carapuce")
        state = self.engine.create_battle([user], [target])
        aliases = self.data.effect_aliases
        for stat_fr, stat in (
            ("attaque", "attack"), ("defense", "defense"), ("attaque_spe", "special_attack"),
            ("defense_spe", "special_defense"), ("vitesse", "speed"),
        ):
            buff = self.move(power=0, category="statut", effect=aliases[f"buff{stat_fr}".replace("_", "")])
            debuff = self.move(power=0, category="statut", effect=aliases[f"debuff{stat_fr}".replace("_", "")])
            self.engine._apply_move_effect(user, target, buff, state)
            self.engine._apply_move_effect(user, target, debuff, state)
            self.assertEqual(user["stages"][stat], 1, stat)
            self.assertEqual(target["stages"][stat], -1, stat)

    def test_fainted_enemy_is_replaced_without_free_action(self):
        player = self.pokemon("pikachu")
        player["stats"]["speed"] = 10000
        move = self.move(power=999)
        player["moves"] = [move]
        first = self.pokemon("carapuce")
        second = self.pokemon("bulbizarre")
        first["hp"] = 1
        state = self.engine.create_battle([player], [first, second])
        second_hp = second["hp"]
        self.engine.play_turn(state, {"kind": "move", "move_id": move["id"]})
        self.assertEqual(first["hp"], 0)
        self.assertEqual(state["enemy_active"], 1)
        self.assertEqual(second["hp"], second_hp)

    def test_player_can_switch_and_use_configured_potion(self):
        first = self.pokemon("pikachu")
        second = self.pokemon("carapuce")
        enemy = self.pokemon("bulbizarre")
        enemy["moves"] = [self.move(move_id="miss", accuracy=0)]
        state = self.engine.create_battle([first, second], [enemy])
        self.engine.play_turn(state, {"kind": "switch", "index": 1})
        self.assertEqual(state["player_active"], 1)
        second["hp"] -= 40
        old_hp = second["hp"]
        self.engine.play_turn(state, {"kind": "item", "item_id": "potion"})
        self.assertGreater(second["hp"], old_hp)
        self.assertEqual(state["player_items"]["potion"], 2)

    def test_player_can_switch_after_active_pokemon_is_ko(self):
        fainted = self.pokemon("pikachu")
        reserve = self.pokemon("carapuce")
        enemy = self.pokemon("bulbizarre")
        state = self.engine.create_battle([fainted, reserve], [enemy])
        fainted["hp"] = 0

        self.engine.play_turn(state, {"kind": "switch", "index": 1})

        self.assertEqual(state["player_active"], 1)
        self.assertGreater(reserve["hp"], 0)
        self.assertTrue(any(entry["kind"] == "switch" for entry in state["log"]))

    def test_player_can_reuse_the_same_attack_without_a_limit(self):
        player = self.pokemon("pikachu")
        player["stats"]["speed"] = 10000
        player["hp"] = player["max_hp"] = 1000
        attack = self.move(move_id="repeatable", power=10)
        player["moves"] = [attack]
        enemy = self.pokemon("bulbizarre")
        enemy["hp"] = enemy["max_hp"] = 10000
        state = self.engine.create_battle([player], [enemy])
        for _ in range(10):
            self.engine.play_turn(state, {"kind": "move", "move_id": attack["id"]})
        uses = [entry for entry in state["log"] if entry["kind"] == "attack" and attack["name"] in entry["text"]]
        self.assertEqual(len(uses), 10)
        self.assertNotIn("pp", attack)

    def test_team_and_wave_generators_respect_tier_bounds(self):
        team_definition = self.data.teams[0]
        self.assertEqual(
            len(self.generator.predefined_team(team_definition["id"])),
            len(team_definition["pokemon"]),
        )
        team = self.generator.random_team(3)
        self.assertEqual(len(team), 3)
        early = self.generator.random_wave_team(1)
        late = self.generator.random_wave_team(20)
        self.assertEqual(len(early), 3)
        self.assertEqual(len(late), 6)
        self.assertTrue(all(min(pokemon["ivs"].values()) >= 0 for pokemon in early))
        self.assertTrue(all(min(pokemon["ivs"].values()) >= 20 for pokemon in late))
        self.assertTrue(all(max(pokemon["ivs"].values()) <= 31 for pokemon in late))

    def test_wave_team_shiny_roll_uses_shiny_variant_with_plain_name(self):
        generation = self.data.config["enemy_generation"]
        original_odds = generation["wave_shiny_odds"]
        generation["wave_shiny_odds"] = 64
        try:
            always = EnemyGenerator(self.data, rng=FixedRandom(0.0)).random_wave_team(1)
            never = EnemyGenerator(self.data, rng=FixedRandom(0.99)).random_wave_team(1)
        finally:
            generation["wave_shiny_odds"] = original_odds
        self.assertTrue(all(pokemon["shiny"] for pokemon in always))
        self.assertTrue(all(not pokemon["name"].lower().endswith("_shiny") for pokemon in always))
        self.assertFalse(any(pokemon["shiny"] for pokemon in never))

    def test_player_battler_uses_owned_attacks_over_species_defaults(self):
        species = self.data.pokemon_by_id["bulbizarre"]
        owned_moves = [move_id for move_id in self.data.attacks if move_id not in species["move_ids"]][:2]
        owned = {"name": "Bulbizarre", "ivs": {}, "stats": {}, "attacks": [self.data.attacks[m]["name"] for m in owned_moves]}
        battler = self.data.player_battler(owned)
        self.assertEqual([move["id"] for move in battler["moves"]], owned_moves)

    def test_predefined_team_calculates_stats_from_member_ivs(self):
        team_definition = self.data.teams[0]
        member = team_definition["pokemon"][0]
        configured_member = {**member, "ivs": {**member["ivs"], "hp": 12}}
        team_definition["pokemon"][0] = configured_member
        try:
            battler = self.generator.predefined_team(team_definition["id"])[0]
        finally:
            team_definition["pokemon"][0] = member
        pokemon_record = self.data.pokemon_by_id[self.generator.data_name_id(member["name"])]
        self.assertEqual(battler["ivs"]["hp"], 12)
        self.assertEqual(battler["stats"]["hp"], pokemon_record["base_stats"]["hp"] + 12)

    def test_enemy_ai_uses_effectiveness_immunities_and_healing_context(self):
        attacker = self.pokemon("pikachu")
        water = self.pokemon("carapuce")
        attacker["moves"] = [
            self.move(move_id="feu", attack_type="feu", power=50, category="special"),
            self.move(move_id="electrik", attack_type="electrik", power=50, category="special"),
        ]
        state = self.engine.create_battle([water], [attacker])
        self.assertEqual(self.engine._enemy_action(state)["move_id"], "electrik")

        plant_poison = self.pokemon("bulbizarre")
        attacker["moves"] = [
            self.move(move_id="toxic", attack_type="poison", power=0, category="statut", effect="poison", effect_chance=100),
            self.move(move_id="flamme", attack_type="feu", power=50, category="special"),
        ]
        state = self.engine.create_battle([plant_poison], [attacker])
        self.assertEqual(self.engine._enemy_action(state)["move_id"], "flamme")

        attacker["moves"] = [
            self.move(move_id="charge", power=40),
            self.move(move_id="soin", power=0, category="statut", effect="heal", effect_chance=100),
        ]
        attacker["hp"] = int(attacker["max_hp"] * 0.25)
        state = self.engine.create_battle([water], [attacker])
        self.assertEqual(self.engine._enemy_action(state)["move_id"], "soin")

    def test_wave_iv_minimum_increases_every_five_waves(self):
        expected_minima = {1: 0, 4: 0, 5: 5, 9: 5, 10: 10, 15: 15, 30: 30, 35: 31, 40: 31, 1000: 31}
        for wave, minimum in expected_minima.items():
            team = self.generator.random_wave_team(wave)
            self.assertTrue(all(min(pokemon["ivs"].values()) >= minimum for pokemon in team), wave)
            self.assertTrue(all(max(pokemon["ivs"].values()) <= 31 for pokemon in team), wave)

    def test_wave_victory_advances_with_new_enemy_team(self):
        player = self.pokemon("pikachu")
        reserve = self.pokemon("carapuce")
        enemy = self.pokemon("carapuce")
        next_enemy = self.pokemon("bulbizarre")
        state = self.engine.create_battle([player, reserve], [enemy], mode="waves", wave=1)
        player["hp"] = 0
        reserve["hp"] = max(1, reserve["max_hp"] // 2)
        enemy["hp"] = 0
        self.engine._check_result(state)
        self.assertEqual(state["status"], "wave_complete")
        self.engine.advance_wave(state, [next_enemy])
        self.assertEqual(state["wave"], 2)
        self.assertEqual(state["status"], "ongoing")
        self.assertIs(self.engine.active(state, "enemy"), next_enemy)
        self.assertEqual(player["hp"], player["max_hp"])
        self.assertEqual(reserve["hp"], reserve["max_hp"])


if __name__ == "__main__":
    unittest.main()