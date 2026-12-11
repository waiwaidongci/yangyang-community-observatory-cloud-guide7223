"""Underwrite weather vouchers: clock-slip matchings, per-night payouts and reserve quotes."""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import releases

MAX_SLIPS = 4
MAX_VOUCHER_TERMS = 8
MAX_QUOTE_POLICIES = 8
# Bounds above are chosen so a fresh quote (24 arrangements x 256 policy sets) finishes inside
# the 100ms counter SLA; repeated quotes are served from the cached batch row.
MAX_ARRANGEMENTS = 120
OFFSET_LIMIT = 180
CONDITIONS = (
    "both_qualified", "exactly_one_qualified", "none_qualified",
    "exactly_one_expired", "both_expired", "any_expired",
    "appointment_open", "otherwise",
)
STATES = ("qualified", "expired", "unfit")


# --------------------------------------------------------------------------
# Input validation and normalized request model
# --------------------------------------------------------------------------

def validate_rules(raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= 12:
        raise ValueError("A term needs one to twelve payout rules")
    rules = []
    for row in raw:
        releases.fields(row, ("when", "payout"))
        when = row["when"]
        if not isinstance(when, list) or not 0 <= len(when) <= len(CONDITIONS) - 1:
            raise ValueError("Rule conditions must be a short list of condition atoms")
        atoms = []
        for atom in when:
            if atom not in CONDITIONS or atom == "otherwise":
                raise ValueError("Unknown rule condition: " + str(atom))
            if atom in atoms:
                raise ValueError("Duplicate condition in one rule")
            atoms.append(atom)
        payout = releases.integer(row["payout"], 0)
        rules.append({"when": atoms, "payout": payout})
    if not any(not rule["when"] for rule in rules):
        raise ValueError("A term needs a fallback rule with an empty condition list")
    return rules


def _runbook(raw):
    releases.fields(raw, ("freshness", "query_at", "appointment",
                          "max_cloud_percent", "min_visibility_km10"))
    appointment = raw["appointment"]
    if not isinstance(appointment, list) or len(appointment) != 2:
        raise ValueError("appointment must be a two-endpoint interval")
    return {
        "freshness": releases.integer(raw["freshness"], 1, 180),
        "query_at": releases.integer(raw["query_at"], 0, 1440),
        "appointment": [
            releases.integer(appointment[0], 0, 1440),
            releases.integer(appointment[1], 1, 1440),
        ],
        "max_cloud_percent": releases.integer(raw["max_cloud_percent"], 0, 100),
        "min_visibility_km10": releases.integer(raw["min_visibility_km10"], 0, 500),
    }


def _slips(raw, station, opposite_ids):
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_SLIPS:
        raise ValueError(f"Each station needs one to {MAX_SLIPS} clock slips")
    slips, seen = [], set()
    for row in raw:
        releases.fields(row, ("id", "offset", "partners"))
        slip_id = releases.key(row["id"])
        if slip_id in seen:
            raise ValueError("Duplicate clock slip id")
        seen.add(slip_id)
        partners = row["partners"]
        if not isinstance(partners, list) or not partners:
            raise ValueError("Each slip must list possible counterpart slips")
        listed = []
        for partner in partners:
            partner_id = releases.key(partner)
            if partner_id not in opposite_ids:
                raise ValueError("Partner slip is unknown at the opposite station")
            if partner_id in listed:
                raise ValueError("Duplicate partner entry")
            listed.append(partner_id)
        slips.append({"id": slip_id, "station": station,
                      "offset": releases.integer(row["offset"], -OFFSET_LIMIT, OFFSET_LIMIT),
                      "partners": listed})
    return slips


def _observation(raw):
    releases.fields(raw, ("observed_at", "cloud_percent", "visibility_km10"))
    return {
        "observed_at": releases.integer(raw["observed_at"], 0, 1440),
        "cloud_percent": releases.integer(raw["cloud_percent"], 0, 100),
        "visibility_km10": releases.integer(raw["visibility_km10"], 0, 500),
    }


def _nights(raw, count):
    if not isinstance(raw, list) or len(raw) != count:
        raise ValueError("One night context is required per park-edge slip")
    nights = []
    for row in raw:
        releases.fields(row, ("night", "park_observation", "ridge_observation"))
        nights.append({
            "night": releases.key(row["night"]),
            "park": _observation(row["park_observation"]),
            "ridge": _observation(row["ridge_observation"]),
        })
    return nights


def _pairings(raw, park_ids, ridge_ids):
    if not isinstance(raw, list):
        raise ValueError("pairings must be a list")
    fixed, seen_park, seen_ridge = {}, set(), set()
    for row in raw:
        releases.fields(row, ("park", "ridge"))
        park, ridge = releases.key(row["park"]), releases.key(row["ridge"])
        if park not in park_ids or ridge not in ridge_ids:
            raise ValueError("Pairing references an unknown slip")
        if park in seen_park or ridge in seen_ridge:
            raise ValueError("A slip cannot be paired twice")
        seen_park.add(park)
        seen_ridge.add(ridge)
        fixed[park] = ridge
    return fixed


def parse_request(data):
    releases.fields(data, ("batch", "desk", "runbook", "park_slips", "ridge_slips",
                           "nights", "voucher_terms"), ("pairings",))
    park_raw = data["park_slips"]
    ridge_raw = data["ridge_slips"]
    if not isinstance(park_raw, list) or not isinstance(ridge_raw, list) or len(park_raw) != len(ridge_raw):
        raise ValueError("The two stations must contribute equal, nonempty slip stacks")
    ridge_pre = [releases.key(row["id"]) for row in ridge_raw]
    park_pre = [releases.key(row["id"]) for row in park_raw]
    if len(set(ridge_pre)) != len(ridge_pre) or len(set(park_pre)) != len(park_pre):
        raise ValueError("Duplicate clock slip id")
    park = _slips(park_raw, "park-edge", set(ridge_pre))
    ridge = _slips(ridge_raw, "ridge", set(park_pre))
    voucher_terms = data["voucher_terms"]
    if not isinstance(voucher_terms, list) or not 1 <= len(voucher_terms) <= MAX_VOUCHER_TERMS:
        raise ValueError(f"Name one to {MAX_VOUCHER_TERMS} voucher terms")
    return {
        "batch": releases.key(data["batch"]),
        "desk": releases.key(data["desk"]),
        "runbook": _runbook(data["runbook"]),
        "park": park,
        "ridge": ridge,
        "nights": _nights(data["nights"], len(park)),
        "voucher_terms": [releases.key(term) for term in voucher_terms],
        "fixed": _pairings(data.get("pairings", []), set(park_pre), set(ridge_pre)),
    }


# --------------------------------------------------------------------------
# Perfect matching enumeration over mutually listed slip edges
# --------------------------------------------------------------------------

def _adjacency(parsed):
    ridge_by_id = {slip["id"]: slip for slip in parsed["ridge"]}
    edges = {}
    for slip in parsed["park"]:
        mutual = set()
        for partner in slip["partners"]:
            if slip["id"] in ridge_by_id[partner]["partners"]:
                mutual.add(partner)
        edges[slip["id"]] = mutual
    return edges


def enumerate_matchings(parsed, fixed=None):
    """Return every ridge-id permutation aligned to the ordered park slips."""
    fixed = parsed["fixed"] if fixed is None else fixed
    edges = _adjacency(parsed)
    ridge_order = [slip["id"] for slip in parsed["ridge"]]
    ridge_index = {slip_id: index for index, slip_id in enumerate(ridge_order)}
    for park, ridge in fixed.items():
        if ridge not in edges[park]:
            raise ValueError("Recovered pairing is not a mutually listed edge")
    park_order = [slip["id"] for slip in parsed["park"]]
    used = [False] * len(ridge_order)
    matchings, assignment = [], [None] * len(park_order)

    def backtrack(position):
        if position == len(park_order):
            matchings.append(tuple(assignment))
            return
        park = park_order[position]
        if park in fixed:
            candidates = [fixed[park]]
        else:
            candidates = sorted(edges[park])
        for ridge in candidates:
            index = ridge_index[ridge]
            if used[index]:
                continue
            used[index] = True
            assignment[position] = ridge
            backtrack(position + 1)
            used[index] = False

    backtrack(0)
    return matchings


# --------------------------------------------------------------------------
# Per-night weather evaluation and term payout
# --------------------------------------------------------------------------

def _station_state(slip, observation, runbook):
    real_at = observation["observed_at"] - slip["offset"]
    age = runbook["query_at"] - real_at
    if age < 0 or age > runbook["freshness"]:
        state = "expired"
    elif (observation["cloud_percent"] > runbook["max_cloud_percent"]
          or observation["visibility_km10"] < runbook["min_visibility_km10"]):
        state = "unfit"
    else:
        state = "qualified"
    return {"slip": slip["id"], "offset": slip["offset"],
            "real_observed_at": real_at, "state": state}


def _night_view(parsed, park_slip, ridge_slip, night):
    runbook = parsed["runbook"]
    park = _station_state(park_slip, night["park"], runbook)
    ridge = _station_state(ridge_slip, night["ridge"], runbook)
    states = [park["state"], ridge["state"]]
    low, high = runbook["appointment"]
    return {
        "night": night["night"],
        "park": park,
        "ridge": ridge,
        "qualified_count": states.count("qualified"),
        "expired_count": states.count("expired"),
        "unfit_count": states.count("unfit"),
        "appointment_open": low <= runbook["query_at"] < high,
    }


def _condition_holds(atom, view):
    if atom == "otherwise":
        return True
    if atom == "both_qualified":
        return view["qualified_count"] == 2
    if atom == "exactly_one_qualified":
        return view["qualified_count"] == 1
    if atom == "none_qualified":
        return view["qualified_count"] == 0
    if atom == "exactly_one_expired":
        return view["expired_count"] == 1
    if atom == "both_expired":
        return view["expired_count"] == 2
    if atom == "any_expired":
        return view["expired_count"] >= 1
    if atom == "appointment_open":
        return view["appointment_open"]
    raise ValueError("Unknown rule condition: " + atom)


def term_payout(rules, view):
    for rule in rules:
        if all(_condition_holds(atom, view) for atom in rule["when"]):
            return rule["payout"]
    return 0


def _arrangement_views(parsed, matchings, voucher_terms, policy_terms, policies):
    ridge_by_id = {slip["id"]: slip for slip in parsed["ridge"]}
    rows = []
    for matching in matchings:
        nights = []
        for position, ridge_id in enumerate(matching):
            park_slip = parsed["park"][position]
            view = _night_view(parsed, park_slip, ridge_by_id[ridge_id], parsed["nights"][position])
            voucher = {term_id: term_payout(voucher_terms[term_id], view)
                       for term_id in parsed["voucher_terms"]}
            policy_payout = {
                policy["id"]: term_payout(policy_terms[policy["term"]], view) for policy in policies
            }
            nights.append({"night": view["night"], "view": view, "voucher": voucher,
                           "policy": policy_payout})
        rows.append({"matching": list(matching), "nights": nights})
    return rows


# --------------------------------------------------------------------------
# Quote computation: voucher extremes and the Pareto premium/reserve frontier
# --------------------------------------------------------------------------

def _voucher_outcomes(parsed, rows):
    outcomes = []
    for term_id in parsed["voucher_terms"]:
        totals = [sum(night["voucher"][term_id] for night in row["nights"]) for row in rows]
        minimum, maximum = min(totals), max(totals)
        outcomes.append({
            "term": term_id,
            "minimum": minimum,
            "maximum": maximum,
            "minimum_matchings": [row["matching"] for row, total in zip(rows, totals) if total == minimum],
            "maximum_matchings": [row["matching"] for row, total in zip(rows, totals) if total == maximum],
        })
    return outcomes


def _reserve_for(row, selected):
    shortfalls = []
    for night in row["nights"]:
        voucher_total = sum(night["voucher"].values())
        policy_total = sum(night["policy"][policy_id] for policy_id in selected)
        shortfalls.append({"night": night["night"], "voucher_payout": voucher_total,
                           "policy_payout": policy_total, "shortfall": max(0, voucher_total - policy_total)})
    return sum(item["shortfall"] for item in shortfalls), shortfalls


def _reserve_table(rows, policies):
    """Integer matrix: reserve_matrix[row][mask] = sum over nights of max(0, voucher - policy cover)."""
    policy_count = len(policies)
    mask_count = 1 << policy_count
    low_bits = [0] * mask_count
    for mask in range(1, mask_count):
        low_bits[mask] = (mask & -mask).bit_length() - 1
    reserve_matrix = []
    for row in rows:
        nights = row["nights"]
        base = [sum(night["voucher"].values()) for night in nights]
        # Per policy, its payout on each night of this arrangement.
        policy_payout = [[night["policy"][policy["id"]] for night in nights] for policy in policies]
        # remaining[mask][night] is the shortfall left after every policy in the mask pays.
        remaining = [[0] * len(nights) for _ in range(mask_count)]
        remaining[0] = base
        column = [0] * mask_count
        column[0] = sum(base)
        for mask in range(1, mask_count):
            index = low_bits[mask]
            payout = policy_payout[index]
            prior = remaining[mask ^ (1 << index)]
            updated = remaining[mask]
            total = 0
            for night, before in enumerate(prior):
                value = before - payout[night]
                if value < 0:
                    value = 0
                updated[night] = value
                total += value
            column[mask] = total
        reserve_matrix.append(column)
    return reserve_matrix


def _frontier(rows, policies):
    policy_count = len(policies)
    reserve_matrix = _reserve_table(rows, policies)
    premiums = [policy["premium"] for policy in policies]
    candidates = []
    for mask in range(1 << policy_count):
        selected = [policies[index]["id"] for index in range(policy_count) if mask & (1 << index)]
        premium = sum(premiums[index] for index in range(policy_count) if mask & (1 << index))
        reserve, witness_index = 0, 0
        for row_index, column in enumerate(reserve_matrix):
            value = column[mask]
            if value > reserve:
                reserve, witness_index = value, row_index
        witness_row = rows[witness_index]
        _, witness_detail = _reserve_for(witness_row, selected)
        candidates.append({
            "premium": premium,
            "reserve": reserve,
            "policies": selected,
            "witness": {"matching": witness_row["matching"], "nights": witness_detail},
        })
    candidates.sort(key=lambda item: (item["premium"], item["reserve"],
                                      len(item["policies"]), item["policies"]))
    frontier = []
    for candidate in candidates:
        if any(kept["premium"] <= candidate["premium"] and kept["reserve"] <= candidate["reserve"]
               for kept in frontier):
            continue
        frontier.append(candidate)
    return frontier


def build_quote(parsed, voucher_terms, policy_terms, policies, fixed=None):
    matchings = enumerate_matchings(parsed, fixed)
    if not matchings:
        raise ValueError("The recovered stubs leave no complete slip arrangement")
    if len(matchings) > MAX_ARRANGEMENTS:
        raise ValueError(f"A quote can compare at most {MAX_ARRANGEMENTS} complete slip arrangements")
    if len(policies) > MAX_QUOTE_POLICIES:
        raise ValueError(f"A quote can compare at most {MAX_QUOTE_POLICIES} available policies")
    rows = _arrangement_views(parsed, matchings, voucher_terms, policy_terms, policies)
    return {
        "batch": parsed["batch"],
        "desk": parsed["desk"],
        "park_order": [slip["id"] for slip in parsed["park"]],
        "arrangement_count": len(matchings),
        "arrangements": [list(matching) for matching in matchings],
        "voucher_outcomes": _voucher_outcomes(parsed, rows),
        "tiers": _frontier(rows, policies),
        "policies": [{"policy": policy["id"], "term": policy["term"], "premium": policy["premium"]}
                     for policy in policies],
    }


def reserve_with_policies(parsed, voucher_terms, policy_terms, policies, fixed):
    """Worst-case reserve for one purchased policy set under the surviving matchings."""
    matchings = enumerate_matchings(parsed, fixed)
    if not matchings:
        raise ValueError("The recovered stubs leave no complete slip arrangement")
    rows = _arrangement_views(parsed, matchings, voucher_terms, policy_terms, policies)
    selected = [policy["id"] for policy in policies]
    reserve = 0
    for row in rows:
        total, _ = _reserve_for(row, selected)
        reserve = max(reserve, total)
    return reserve


def choose_tier(tiers, max_premium, max_reserve, preference):
    if preference not in ("premium", "reserve"):
        raise ValueError("preference must be premium or reserve")
    feasible = [tier for tier in tiers
                if tier["premium"] <= max_premium and tier["reserve"] <= max_reserve]
    pool = feasible or tiers
    if preference == "premium":
        chosen = min(pool, key=lambda tier: (tier["premium"], tier["reserve"], tier["policies"]))
    else:
        chosen = min(pool, key=lambda tier: (tier["reserve"], tier["premium"], tier["policies"]))
    return chosen, bool(feasible)


# --------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------

def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS uw_desks (
        id TEXT PRIMARY KEY, cash INTEGER NOT NULL, digest TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS uw_terms (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('voucher','policy')),
        rules TEXT NOT NULL, digest TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS uw_policies (
        id TEXT PRIMARY KEY, term TEXT NOT NULL REFERENCES uw_terms(id),
        premium INTEGER NOT NULL, available INTEGER NOT NULL,
        sold_order TEXT, digest TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS uw_batches (
        id TEXT PRIMARY KEY, desk TEXT NOT NULL REFERENCES uw_desks(id),
        request TEXT NOT NULL, digest TEXT NOT NULL, quote TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS uw_batch_pairings (
        batch TEXT NOT NULL REFERENCES uw_batches(id), park TEXT NOT NULL,
        ridge TEXT NOT NULL, source TEXT NOT NULL,
        PRIMARY KEY(batch,park)
    )""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS uw_pairing_ridge
                  ON uw_batch_pairings(batch,ridge)""")
    db.execute("""CREATE TABLE IF NOT EXISTS uw_orders (
        id TEXT PRIMARY KEY, batch TEXT NOT NULL REFERENCES uw_batches(id),
        desk TEXT NOT NULL REFERENCES uw_desks(id), preference TEXT NOT NULL,
        max_premium INTEGER NOT NULL, max_reserve INTEGER NOT NULL,
        premium INTEGER NOT NULL, signed_reserve INTEGER NOT NULL,
        current_reserve INTEGER NOT NULL, signed_pairings TEXT NOT NULL,
        signed_quote TEXT NOT NULL, digest TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS uw_order_policies (
        "order" TEXT NOT NULL REFERENCES uw_orders(id),
        policy TEXT NOT NULL PRIMARY KEY REFERENCES uw_policies(id)
    )""")


def _desk(db, desk_id):
    row = db.execute("SELECT * FROM uw_desks WHERE id=?", (releases.key(desk_id),)).fetchone()
    if row is None:
        raise ServiceError(404, "desk_unknown", "Underwriting desk is unavailable")
    return dict(row)


def _term(db, term_id):
    row = db.execute("SELECT * FROM uw_terms WHERE id=?", (releases.key(term_id),)).fetchone()
    if row is None:
        raise ServiceError(404, "term_unknown", "Weather term is unavailable")
    return dict(row)


def _terms_map(db, term_ids, kind):
    terms = {}
    for term_id in term_ids:
        row = _term(db, term_id)
        if row["kind"] != kind:
            raise ServiceError(422, "term_kind_conflict", f"{term_id} is not a {kind} term")
        terms[term_id] = json.loads(row["rules"])
    return terms


def _policy_terms_map(db, policies):
    return _terms_map(db, {policy["term"] for policy in policies}, "policy")


def register_term(db, data):
    releases.fields(data, ("term", "kind", "rules"))
    term_id, kind = releases.key(data["term"]), data["kind"]
    if kind not in ("voucher", "policy"):
        raise ValueError("kind must be voucher or policy")
    rules = validate_rules(data["rules"])
    digest = payload_hash({"kind": kind, "rules": rules})
    previous = db.execute("SELECT * FROM uw_terms WHERE id=?", (term_id,)).fetchone()
    if previous:
        if (previous["kind"], previous["digest"]) != (kind, digest):
            raise ServiceError(409, "term_conflict", "Term identifier already carries different rules")
        return {"term": term_id, "kind": kind, "rules": rules, "replayed": True}
    db.execute("INSERT INTO uw_terms VALUES(?,?,?,?)", (term_id, kind, encode(rules), digest))
    return {"term": term_id, "kind": kind, "rules": rules, "replayed": False}


def register_policy(db, data):
    releases.fields(data, ("policy", "term", "premium"))
    policy_id, term_id = releases.key(data["policy"]), releases.key(data["term"])
    premium = releases.integer(data["premium"], 0)
    term = _term(db, term_id)
    if term["kind"] != "policy":
        raise ServiceError(422, "term_kind_conflict", "A policy must reference a policy term")
    digest = payload_hash({"term": term_id, "premium": premium})
    previous = db.execute("SELECT * FROM uw_policies WHERE id=?", (policy_id,)).fetchone()
    if previous:
        if (previous["term"], previous["premium"], previous["digest"]) != (term_id, premium, digest):
            raise ServiceError(409, "policy_conflict", "Policy identifier already carries different terms")
        return {"policy": policy_id, "term": term_id, "premium": premium,
                "available": bool(previous["available"]), "replayed": True}
    db.execute("INSERT INTO uw_policies VALUES(?,?,?,1,NULL,?)",
               (policy_id, term_id, premium, digest))
    return {"policy": policy_id, "term": term_id, "premium": premium,
            "available": True, "replayed": False}


def open_desk(db, data):
    releases.fields(data, ("desk", "cash"))
    desk_id, cash = releases.key(data["desk"]), releases.integer(data["cash"], 0)
    digest = payload_hash({"cash": cash})
    previous = db.execute("SELECT * FROM uw_desks WHERE id=?", (desk_id,)).fetchone()
    if previous:
        if previous["digest"] != digest:
            raise ServiceError(409, "desk_conflict", "Desk identifier already opened with another float")
        return {"desk": desk_id, "cash": previous["cash"], "replayed": True}
    db.execute("INSERT INTO uw_desks VALUES(?,?,?)", (desk_id, cash, digest))
    return {"desk": desk_id, "cash": cash, "replayed": False}


def _escrow(db, desk_id):
    row = db.execute("""SELECT coalesce(sum(current_reserve),0) AS reserve,
                               coalesce(sum(premium),0) AS premium, count(*) AS orders
                        FROM uw_orders WHERE desk=?""", (desk_id,)).fetchone()
    return dict(row)


def show_desk(db, data):
    releases.fields(data, ("desk",))
    desk = _desk(db, data["desk"])
    escrow = _escrow(db, desk["id"])
    return {"desk": desk["id"], "cash": desk["cash"], "escrowed_tokens": escrow["reserve"],
            "premium_spent": escrow["premium"], "order_count": escrow["orders"]}


def _available_policies(db):
    rows = db.execute("""SELECT id, term, premium FROM uw_policies
                         WHERE available=1 ORDER BY id""").fetchall()
    return [dict(row) for row in rows]


def _load_batch(db, batch_id):
    row = db.execute("SELECT * FROM uw_batches WHERE id=?", (releases.key(batch_id),)).fetchone()
    if row is None:
        raise ServiceError(404, "batch_unknown", "Weather cover quote is unavailable")
    return dict(row)


def _fixed_pairings(db, batch_id):
    rows = db.execute("""SELECT park, ridge, source FROM uw_batch_pairings
                         WHERE batch=? ORDER BY park""", (batch_id,)).fetchall()
    return {row["park"]: row["ridge"] for row in rows}, [dict(row) for row in rows]


def _rebuild_quote(db, parsed, fixed):
    voucher_terms = _terms_map(db, parsed["voucher_terms"], "voucher")
    policies = _available_policies(db)
    policy_terms = _policy_terms_map(db, policies)
    quote = build_quote(parsed, voucher_terms, policy_terms, policies, fixed)
    return quote


def price_cover(db, data):
    parsed = parse_request(data)
    _desk(db, parsed["desk"])
    terms = _terms_map(db, parsed["voucher_terms"], "voucher")
    digest = payload_hash(data)
    previous = db.execute("SELECT * FROM uw_batches WHERE id=?", (parsed["batch"],)).fetchone()
    if previous:
        if previous["digest"] != digest:
            raise ServiceError(409, "batch_conflict", "Batch identifier already prices another request")
        return json.loads(previous["quote"]) | {"replayed": True}
    policies = _available_policies(db)
    policy_terms = _policy_terms_map(db, policies)
    quote = build_quote(parsed, terms, policy_terms, policies)
    db.execute("INSERT INTO uw_batches VALUES(?,?,?,?,?)",
               (parsed["batch"], parsed["desk"], encode(parsed), digest, encode(quote)))
    for park, ridge in parsed["fixed"].items():
        db.execute("INSERT INTO uw_batch_pairings VALUES(?,?,?,?)",
                   (parsed["batch"], park, ridge, "quote"))
    return quote | {"replayed": False}


def sign_order(db, data):
    releases.fields(data, ("order", "batch", "max_premium", "max_reserve", "preference"))
    order_id = releases.key(data["order"])
    batch = _load_batch(db, releases.key(data["batch"]))
    desk = _desk(db, batch["desk"])
    max_premium = releases.integer(data["max_premium"], 0)
    max_reserve = releases.integer(data["max_reserve"], 0)
    digest = payload_hash({"batch": batch["id"], "max_premium": max_premium,
                           "max_reserve": max_reserve, "preference": data["preference"]})
    previous = db.execute("SELECT * FROM uw_orders WHERE id=?", (order_id,)).fetchone()
    if previous:
        if previous["digest"] != digest or previous["batch"] != batch["id"]:
            raise ServiceError(409, "order_conflict", "Order identifier carries another signing request")
        return _order_response(db, previous, replayed=True)

    parsed = json.loads(batch["request"])
    voucher_terms = _terms_map(db, parsed["voucher_terms"], "voucher")
    fixed, _ = _fixed_pairings(db, batch["id"])
    # Rebuild the frontier from policies still on sale: another desk may have signed since pricing.
    current_policies = _available_policies(db)
    policy_terms = _policy_terms_map(db, current_policies)
    current_quote = build_quote(parsed, voucher_terms, policy_terms, current_policies, fixed)
    tier, within_budget = choose_tier(current_quote["tiers"], max_premium, max_reserve, data["preference"])
    needed = tier["premium"] + tier["reserve"]
    if desk["cash"] < needed:
        raise ServiceError(409, "cash_insufficient",
                           f"Desk needs {needed} tokens for premium and reserve")
    chosen = tier["policies"]
    if chosen:
        claimed = db.execute(
            f"UPDATE uw_policies SET available=0, sold_order=? WHERE id IN "
            f"({','.join('?' for _ in chosen)}) AND available=1",
            [order_id, *chosen]).rowcount
        if claimed != len(chosen):
            raise ServiceError(409, "policy_taken", "A selected policy was already sold")
    fixed, pairing_rows = _fixed_pairings(db, batch["id"])
    signed_quote = encode({"witness": tier["witness"], "within_budget": within_budget})
    db.execute("""INSERT INTO uw_orders VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
               (order_id, batch["id"], desk["id"], data["preference"], max_premium, max_reserve,
                tier["premium"], tier["reserve"], tier["reserve"], encode(pairing_rows),
                signed_quote, digest))
    for policy_id in chosen:
        db.execute('INSERT INTO uw_order_policies("order",policy) VALUES(?,?)',
                   (order_id, policy_id))
    db.execute("UPDATE uw_desks SET cash=? WHERE id=?", (desk["cash"] - needed, desk["id"]))
    return _order_response(
        db, db.execute("SELECT * FROM uw_orders WHERE id=?", (order_id,)).fetchone(),
        replayed=False)


def _order_response(db, row, replayed):
    row = dict(row)
    policies = [record["policy"] for record in db.execute(
        'SELECT policy FROM uw_order_policies WHERE "order"=? ORDER BY policy', (row["id"],))]
    signed_quote = json.loads(row["signed_quote"])
    response = {
        "order": row["id"], "batch": row["batch"], "desk": row["desk"],
        "preference": row["preference"], "max_premium": row["max_premium"],
        "max_reserve": row["max_reserve"], "premium": row["premium"],
        "signed_reserve": row["signed_reserve"], "current_reserve": row["current_reserve"],
        "signed_pairings": json.loads(row["signed_pairings"]), "policies": policies,
        "replayed": replayed,
        "within_budget": signed_quote["within_budget"], "witness": signed_quote["witness"],
    }
    return response


def receive_stub(db, data):
    releases.fields(data, ("batch", "park", "ridge", "source"))
    batch = _load_batch(db, data["batch"])
    parsed = json.loads(batch["request"])
    park, ridge = releases.key(data["park"]), releases.key(data["ridge"])
    source = releases.key(data["source"])
    fixed, _ = _fixed_pairings(db, batch["id"])
    if park in fixed:
        if fixed[park] == ridge:
            added = False
        else:
            raise ServiceError(422, "pairing_conflict", "Park slip already recovered with another partner")
    elif ridge in fixed.values():
        raise ServiceError(422, "pairing_conflict", "Ridge slip already recovered with another partner")
    else:
        candidate = fixed | {park: ridge}
        enumerate_matchings(parsed, candidate)  # raises ValueError when no arrangement survives
        db.execute("INSERT INTO uw_batch_pairings VALUES(?,?,?,?)",
                   (batch["id"], park, ridge, source))
        fixed = candidate
        added = True

    refreshed = _rebuild_quote(db, parsed, fixed)
    db.execute("UPDATE uw_batches SET quote=? WHERE id=?", (encode(refreshed), batch["id"]))
    voucher_terms = _terms_map(db, parsed["voucher_terms"], "voucher")
    order_rows = db.execute("SELECT * FROM uw_orders WHERE batch=? ORDER BY id", (batch["id"],)).fetchall()
    adjustments = []
    for row in order_rows:
        order = dict(row)
        policy_rows = [dict(record) for record in db.execute(
            """SELECT p.id, p.term, p.premium FROM uw_order_policies o
               JOIN uw_policies p ON p.id=o.policy WHERE o."order"=? ORDER BY p.id""", (order["id"],))]
        policy_terms = _policy_terms_map(db, policy_rows)
        reserve_now = reserve_with_policies(parsed, voucher_terms, policy_terms, policy_rows, fixed)
        refunded = order["current_reserve"] - reserve_now
        if refunded < 0:
            raise RuntimeError("Additional stubs cannot increase a signed reserve")
        if refunded:
            desk = _desk(db, order["desk"])
            db.execute("UPDATE uw_desks SET cash=? WHERE id=?",
                       (desk["cash"] + refunded, desk["id"]))
        db.execute("UPDATE uw_orders SET current_reserve=? WHERE id=?",
                   (reserve_now, order["id"]))
        adjustments.append({"order": order["id"], "reserve_before": order["current_reserve"],
                            "reserve_now": reserve_now, "refunded": refunded})
    desk = _desk(db, batch["desk"])
    return {"batch": batch["id"], "added": added, "remaining_arrangements": refreshed["arrangement_count"],
            "pairings": [{"park": key, "ridge": value} for key, value in sorted(fixed.items())],
            "orders": adjustments, "desk_cash": desk["cash"]}


def read_order(db, data):
    releases.fields(data, ("order",))
    row = db.execute("SELECT * FROM uw_orders WHERE id=?", (releases.key(data["order"]),)).fetchone()
    if row is None:
        raise ServiceError(404, "order_unknown", "Underwriting order is unavailable")
    fixed, pairing_rows = _fixed_pairings(db, row["batch"])
    response = _order_response(db, row, replayed=False)
    response["current_pairings"] = pairing_rows
    response["reserve_released"] = row["signed_reserve"] - row["current_reserve"]
    return response
