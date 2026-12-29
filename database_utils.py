import re
import asyncio
import aiohttp
import asyncpg
import config

# --- POOL DI CONNESSIONI GLOBALE ---
pool = None

async def init_pool():
    global pool
    pool = await asyncpg.create_pool(config.DATABASE_URL, statement_cache_size=0, min_size=2, max_size=10)

# Memoria RAM per gli alias
ALIASES_CACHE = {}

async def load_aliases():
    """Carica tutti gli alias dal database alla RAM quando il bot si accende."""
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT old_name, new_name FROM Aliases")
        ALIASES_CACHE.clear()
        for row in rows:
            ALIASES_CACHE[row['old_name'].lower()] = row['new_name']
    print(f"🔄 Caricati {len(ALIASES_CACHE)} alias dal database.")

def get_main_name(player_name: str) -> str:
    """Risolve gli alias a cascata con protezione anti-loop."""
    current_name = player_name
    visitati = set()

    while current_name.lower() in ALIASES_CACHE:
        next_name = ALIASES_CACHE[current_name.lower()]
        if next_name.lower() == current_name.lower() or next_name.lower() in visitati:
            current_name = next_name
            break
        visitati.add(current_name.lower())
        current_name = next_name

    return current_name

# --- MOTORE MOJANG UUID & ALIAS AUTOMATICI ---

async def get_mojang_uuid(player_name: str, session: aiohttp.ClientSession = None):
    """Interroga l'API di Mojang per ottenere l'UUID univoco di un giocatore."""
    url = f"https://api.mojang.com/users/profiles/minecraft/{player_name.strip()}"
    timeout = aiohttp.ClientTimeout(total=5)
    try:
        if session is not None:
            async with session.get(url, timeout=timeout) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return data.get("id")
        else:
            async with aiohttp.ClientSession() as temp_session:
                async with temp_session.get(url, timeout=timeout) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        return data.get("id")
    except Exception as e:
        print(f"⚠️ Errore API Mojang per {player_name}: {e}")
    return None

async def get_name_from_uuid(uuid_str: str, session: aiohttp.ClientSession = None):
    """Interroga l'API di Mojang per ottenere il nome attuale a partire da un UUID."""
    url = f"https://sessionserver.mojang.com/session/minecraft/profile/{uuid_str}"
    timeout = aiohttp.ClientTimeout(total=5)
    try:
        if session is not None:
            async with session.get(url, timeout=timeout) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return data.get("name")
        else:
            async with aiohttp.ClientSession() as temp_session:
                async with temp_session.get(url, timeout=timeout) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        return data.get("name")
    except Exception as e:
        print(f"⚠️ Errore API Mojang per UUID {uuid_str}: {e}")
    return None

async def flatten_aliases_in_db(conn, old_target: str, new_target: str):
    """Appiattisce tutte le catene nel DB (case-insensitive) e spezza eventuali loop."""
    # 1. Chiunque puntasse a old_target ora punta a new_target
    await conn.execute(
        "UPDATE Aliases SET new_name = $1 WHERE LOWER(new_name) = LOWER($2)",
        new_target, old_target
    )
    # 2. Rimuove eventuali record uscenti da new_target (anche con maiuscole diverse) per evitare loop
    await conn.execute(
        "DELETE FROM Aliases WHERE LOWER(old_name) = LOWER($1)",
        new_target
    )
    # 3. Voce di sicurezza per preservare le maiuscole del nome principale
    await conn.execute(
        "INSERT INTO Aliases (old_name, new_name) VALUES ($1, $2) ON CONFLICT (old_name) DO UPDATE SET new_name = $2",
        new_target.lower(), new_target
    )
    # 4. Appiattisce ricorsivamente eventuali catene residue più profonde di 1 livello
    await conn.execute("""
        WITH RECURSIVE resolved AS (
            SELECT old_name, new_name, ARRAY[LOWER(old_name)] AS visited
            FROM Aliases
            UNION ALL
            SELECT r.old_name, a.new_name, r.visited || LOWER(a.old_name)
            FROM resolved r
            JOIN Aliases a ON LOWER(r.new_name) = LOWER(a.old_name)
            WHERE LOWER(a.old_name) != LOWER(a.new_name)
              AND NOT (LOWER(a.new_name) = ANY(r.visited))
        ),
        final_targets AS (
            SELECT DISTINCT ON (old_name) old_name, new_name
            FROM resolved
            ORDER BY old_name, array_length(visited, 1) DESC
        )
        UPDATE Aliases a
        SET new_name = f.new_name
        FROM final_targets f
        WHERE a.old_name = f.old_name
          AND a.new_name != f.new_name
    """)

async def check_and_update_uuid_alias(player_name: str):
    """Controlla l'UUID durante l'inserimento di un WR. Gestisce sia account principali che Alt."""
    clean_name = player_name.strip()
    uuid = await get_mojang_uuid(clean_name)
    if not uuid:
        return

    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT main_name, last_known_name, is_main FROM player_uuids WHERE uuid = $1", uuid)
        if row:
            stored_main = row['main_name']
            last_known = row['last_known_name']
            is_main = row['is_main']

            if clean_name.lower() != last_known.lower():
                if is_main:
                    await conn.execute("UPDATE player_uuids SET last_known_name = $1 WHERE uuid = $2", clean_name, uuid)
                    await conn.execute("UPDATE player_uuids SET main_name = $1 WHERE LOWER(main_name) = LOWER($2)", clean_name, stored_main)
                    await conn.execute("DELETE FROM Aliases WHERE LOWER(old_name) = LOWER($1)", stored_main)
                    await conn.execute(
                        "INSERT INTO Aliases (old_name, new_name) VALUES ($1, $2) ON CONFLICT (old_name) DO UPDATE SET new_name = $2",
                        stored_main.lower(), clean_name
                    )
                    await flatten_aliases_in_db(conn, stored_main, clean_name)
                else:
                    await conn.execute("UPDATE player_uuids SET last_known_name = $1 WHERE uuid = $2", clean_name, uuid)
                    if clean_name.lower() != stored_main.lower():
                        await conn.execute("DELETE FROM Aliases WHERE LOWER(old_name) = LOWER($1)", clean_name)
                        await conn.execute(
                            "INSERT INTO Aliases (old_name, new_name) VALUES ($1, $2) ON CONFLICT (old_name) DO UPDATE SET new_name = $2",
                            clean_name.lower(), stored_main
                        )
                await load_aliases()
        else:
            resolved_main = get_main_name(clean_name)
            is_main_account = (resolved_main.lower() == clean_name.lower())
            await conn.execute(
                "INSERT INTO player_uuids (uuid, main_name, last_known_name, is_main) VALUES ($1, $2, $3, $4)",
                uuid, resolved_main, clean_name, is_main_account
            )

async def sync_all_uuids() -> list[str]:
    """Scansiona tutti gli UUID su Mojang, aggiorna DB e appiattisce gli alias. Restituisce i cambi rilevati."""
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT uuid, main_name, last_known_name, is_main FROM player_uuids")

    cambi_rilevati = []

    async with aiohttp.ClientSession() as session:
        for row in rows:
            uuid = row['uuid']
            last_known = row['last_known_name']
            is_main = row['is_main']

            current_name = await get_name_from_uuid(uuid, session=session)

            if current_name and current_name.lower() != last_known.lower():
                async with pool.acquire() as conn:
                    # Rilegge main_name aggiornato dal DB nel caso il main abbia cambiato nick nello stesso ciclo
                    current_main = await conn.fetchval("SELECT main_name FROM player_uuids WHERE uuid = $1", uuid)
                    if not current_main:
                        continue

                    if is_main:
                        await conn.execute("UPDATE player_uuids SET last_known_name = $1 WHERE uuid = $2", current_name, uuid)
                        await conn.execute("UPDATE player_uuids SET main_name = $1 WHERE LOWER(main_name) = LOWER($2)", current_name, current_main)
                        await conn.execute("DELETE FROM Aliases WHERE LOWER(old_name) = LOWER($1)", current_main)
                        await conn.execute(
                            "INSERT INTO Aliases (old_name, new_name) VALUES ($1, $2) ON CONFLICT (old_name) DO UPDATE SET new_name = $2",
                            current_main.lower(), current_name
                        )
                        await flatten_aliases_in_db(conn, current_main, current_name)
                        cambi_rilevati.append(f"👑 `{current_main}` ➔ **{current_name}** (Principale)")
                    else:
                        await conn.execute("UPDATE player_uuids SET last_known_name = $1 WHERE uuid = $2", current_name, uuid)
                        if current_name.lower() != current_main.lower():
                            await conn.execute("DELETE FROM Aliases WHERE LOWER(old_name) = LOWER($1)", current_name)
                            await conn.execute(
                                "INSERT INTO Aliases (old_name, new_name) VALUES ($1, $2) ON CONFLICT (old_name) DO UPDATE SET new_name = $2",
                                current_name.lower(), current_main
                            )
                        cambi_rilevati.append(f"🎭 `{last_known}` ➔ `{current_name}` (Alt di **{current_main}**)")

            await asyncio.sleep(1.5)

    if cambi_rilevati:
        await load_aliases()

    return cambi_rilevati

# --- FUNZIONI CLASSIFICHE E WR ---

async def get_wr_count(bot, player_name):
    target_name = get_main_name(player_name)
    count = 0

    async with pool.acquire() as conn:
        query = """
            SELECT player_name
            FROM WorldRecords r1
            WHERE time = (SELECT MIN(time) FROM WorldRecords r2 WHERE LOWER(r1.build_name) = LOWER(r2.build_name))
        """
        rows = await conn.fetch(query)

        for row in rows:
            if get_main_name(row['player_name']).lower() == target_name.lower():
                count += 1

    return count

async def get_wr_rounds_info(bot):
    channel = bot.get_channel(config.RANKINGS_CHANNEL_ID)
    if not channel: return 0, "Sconosciuto"

    async for message in channel.history(limit=50):
        if not message.content: continue
        lines = message.content.split('\n')
        for i, line in enumerate(lines):
            if ":first_place:" in line and "Rounds" in line:
                match = re.search(r'(\d+)\s*Rounds', line, re.IGNORECASE)
                old_rounds = int(match.group(1)) if match else 0
                old_holders = []
                for j in range(i+1, min(i+10, len(lines))):
                    if ":second_place:" in lines[j] or ":third_place:" in lines[j]: break
                    if "|" in lines[j] and "[" in lines[j] and "]" in lines[j]:
                        holder_match = re.search(r'\[(.*?)\]', lines[j])
                        if holder_match: old_holders.append(holder_match.group(1).replace("&amp;", "&").strip())

                holders_str = " / ".join(old_holders) if old_holders else "Sconosciuto"
                return old_rounds, holders_str
    return 0, "Sconosciuto"

async def get_sim_wr_link(bot, build_name):
    channel = bot.get_channel(config.SIM_WR_CHANNEL_ID)
    if not channel: return None

    build_clean = build_name.lower().strip()
    async for message in channel.history(limit=500):
        if not message.content: continue
        lines = message.content.split('\n')
        for line in lines:
            clean_line = line.lower().replace("*", "").replace("_", "").replace(">", "").strip()
            if clean_line.startswith(f"{build_clean}:") or clean_line.startswith(f"{build_clean} :"):
                return message.jump_url
    return None

async def get_top_players(limit=15):
    async with pool.acquire() as conn:
        query = """
            SELECT player_name, COUNT(*) as wr_count
            FROM WorldRecords r1
            WHERE time = (SELECT MIN(time) FROM WorldRecords r2 WHERE LOWER(r1.build_name) = LOWER(r2.build_name))
            GROUP BY LOWER(player_name), player_name
            ORDER BY wr_count DESC
            LIMIT $1
        """
        rows = await conn.fetch(query, limit)
        return [(r['player_name'], r['wr_count']) for r in rows]

async def generate_build_message(build_name: str) -> str:
    async with pool.acquire() as conn:
        query = """
            SELECT player_name, time
            FROM WorldRecords
            WHERE LOWER(build_name) = LOWER($1)
        """
        rows = await conn.fetch(query, build_name)

    best_times = {}
    display_names = {}

    for row in rows:
        p_name = row['player_name']
        t_val = row['time']
        norm_name = get_main_name(p_name)

        if norm_name not in best_times or t_val < best_times[norm_name]:
            best_times[norm_name] = t_val
            if p_name.lower() != norm_name.lower():
                display_names[norm_name] = norm_name
            else:
                display_names[norm_name] = p_name

    tempi_raggruppati = {}
    for norm_name, t_val in best_times.items():
        nome_estetico = display_names.get(norm_name, norm_name)
        safe_player = nome_estetico.replace("_", "\\_")
        if t_val not in tempi_raggruppati:
            tempi_raggruppati[t_val] = []
        tempi_raggruppati[t_val].append(safe_player)

    tempi_ordinati = sorted(tempi_raggruppati.keys())
    testo = f"Build: {build_name}\n"

    if len(tempi_ordinati) > 0:
        t1 = tempi_ordinati[0]
        p1 = "/".join(tempi_raggruppati[t1])
        testo += f"> :first_place: - **__{p1} {t1}__**\n"
    else: testo += "> :first_place: - \n"

    if len(tempi_ordinati) > 1:
        t2 = tempi_ordinati[1]
        p2 = "/".join(tempi_raggruppati[t2])
        testo += f"> :second_place: - {p2} {t2}\n"
    else: testo += "> :second_place: - \n"

    if len(tempi_ordinati) > 2:
        t3 = tempi_ordinati[2]
        p3 = "/".join(tempi_raggruppati[t3])
        testo += f"> :third_place: - {p3} {t3}"
    else: testo += "> :third_place: - "

    return testo

async def log_action(admin_id: int, azione: str, dettagli: str):
    """Salva un log interno delle azioni dello staff su Supabase."""
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO changelogs (admin_id, azione, dettagli) VALUES ($1, $2, $3)",
                admin_id, azione, dettagli
            )
    except Exception as e:
        print(f"⚠️ Errore salvataggio log: {e}")

async def save_button_memory(message_id: int, build_name: str, player_name: str, time_val: str, tipo: str, update_msg_id: int = None):
    try:
        async with pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO buttonmemory (message_id, build_name, player_name, time_val, tipo, update_msg_id)
                VALUES ($1, $2, $3, $4, $5, $6)
                ON CONFLICT (message_id)
                DO UPDATE SET build_name = EXCLUDED.build_name, player_name = EXCLUDED.player_name, time_val = EXCLUDED.time_val, update_msg_id = COALESCE(EXCLUDED.update_msg_id, buttonmemory.update_msg_id)
            """, message_id, build_name, player_name, str(time_val), tipo, update_msg_id)
    except Exception as e:
        print(f"⚠️ Errore salvataggio buttonmemory: {e}")

async def get_button_memory(message_id: int):
    try:
        async with pool.acquire() as conn:
            return await conn.fetchrow(
                "SELECT build_name, player_name, time_val, tipo, update_msg_id FROM buttonmemory WHERE message_id = $1",
                message_id
            )
    except Exception as e:
        print(f"⚠️ Errore lettura buttonmemory: {e}")
        return None

async def delete_button_memory(message_id: int):
    try:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM buttonmemory WHERE message_id = $1", message_id)
    except Exception as e:
        print(f"⚠️ Errore cancellazione buttonmemory: {e}")

async def save_round_button_memory(message_id: int, def_r: str, def_w: str, def_o: str, def_t: str, update_msg_id: int = None):
    try:
        async with pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO roundbuttonmemory (message_id, def_r, def_w, def_o, def_t, update_msg_id)
                VALUES ($1, $2, $3, $4, $5, $6)
                ON CONFLICT (message_id)
                DO UPDATE SET def_r = EXCLUDED.def_r, def_w = EXCLUDED.def_w, def_o = EXCLUDED.def_o, def_t = EXCLUDED.def_t, update_msg_id = COALESCE(EXCLUDED.update_msg_id, roundbuttonmemory.update_msg_id)
            """, message_id, str(def_r), str(def_w), str(def_o), str(def_t), update_msg_id)
    except Exception as e:
        print(f"⚠️ Errore salvataggio roundbuttonmemory: {e}")

async def get_round_button_memory(message_id: int):
    try:
        async with pool.acquire() as conn:
            return await conn.fetchrow(
                "SELECT def_r, def_w, def_o, def_t, update_msg_id FROM roundbuttonmemory WHERE message_id = $1",
                message_id
            )
    except Exception as e:
        print(f"⚠️ Errore lettura roundbuttonmemory: {e}")
        return None

async def delete_round_button_memory(message_id: int):
    try:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM roundbuttonmemory WHERE message_id = $1", message_id)
    except Exception as e:
        print(f"⚠️ Errore cancellazione roundbuttonmemory: {e}")

async def upsert_tourney_hof(sigla: str, edizione: str, primo: str, secondo: str, terzo: str, note: str = ""):
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO tourney_hof (sigla, edizione, primo, secondo, terzo, note)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (sigla, edizione)
            DO UPDATE SET primo = EXCLUDED.primo, secondo = EXCLUDED.secondo, terzo = EXCLUDED.terzo, note = EXCLUDED.note
        """, sigla.upper().strip(), edizione.strip(), primo.strip(), secondo.strip(), terzo.strip(), note.strip())

async def delete_tourney_hof(sigla: str, edizione: str) -> bool:
    async with pool.acquire() as conn:
        res = await conn.execute(
            "DELETE FROM tourney_hof WHERE UPPER(sigla) = UPPER($1) AND LOWER(edizione) = LOWER($2)",
            sigla.strip(), edizione.strip()
        )
        return res != "DELETE 0"

async def generate_hof_embed_text() -> str:
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT sigla, edizione, primo, secondo, terzo, note FROM tourney_hof ORDER BY edizione ASC")

    sbit_list = []
    sbil_list = []

    for r in rows:
        p1 = get_main_name(r['primo']).replace("_", "\\_")
        p2 = get_main_name(r['secondo']).replace("_", "\\_")
        p3 = get_main_name(r['terzo']).replace("_", "\\_")
        note_str = f" *({r['note']})*" if r['note'] else ""

        blocco = (
            f"🏆 **{r['sigla']} {r['edizione']}**{note_str}\n"
            f"> :first_place: **__{p1}__**\n"
            f"> :second_place: **{p2}**\n"
            f"> :third_place: {p3}"
        )

        if r['sigla'].upper() == "SBIT":
            sbit_list.append(blocco)
        else:
            sbil_list.append(blocco)

    testo = "# Hall of Fame\n\n"
    testo += "## ☀️ **SBIT** (Summer Tourney)\n"
    testo += "\n\n".join(sbit_list) if sbit_list else "*Nessuna edizione registrata.*"
    testo += "\n\n## ❄️ **SBIL** (Winter Tourney)\n"
    testo += "\n\n".join(sbil_list) if sbil_list else "*Nessuna edizione registrata.*"

    return testo

async def get_player_trophies(player_name: str) -> list[str]:
    target_norm = get_main_name(player_name).lower()
    trophies = []

    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT sigla, edizione, primo, secondo, terzo FROM tourney_hof ORDER BY edizione ASC")

    for r in rows:
        sigla = r['sigla'].upper()
        ed = r['edizione']

        if get_main_name(r['primo']).lower() == target_norm:
            trophies.append(f"🥇 **{sigla} {ed}**")
        if get_main_name(r['secondo']).lower() == target_norm:
            trophies.append(f"🥈 **{sigla} {ed}**")
        if get_main_name(r['terzo']).lower() == target_norm:
            trophies.append(f"🥉 **{sigla} {ed}**")

    return trophies
