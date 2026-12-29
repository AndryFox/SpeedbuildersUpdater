import discord
from discord import app_commands
from discord.ext import commands

import config
import database_utils
import ui_components
import rankings

class AdminCommands(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    # --- FUNZIONE DI AUTOCOMPLETAMENTO PER GLI ALIAS ---
    async def alias_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        current_lower = current.lower()
        choices = []

        for old_name, new_name in database_utils.ALIASES_CACHE.items():
            if old_name.lower() == new_name.lower():
                continue

            if not current_lower or current_lower in old_name.lower() or current_lower in new_name.lower():
                label = f"{old_name} ➔ {new_name}"
                choices.append(app_commands.Choice(name=label[:100], value=old_name))

        return sorted(choices, key=lambda x: x.name.lower())[:25]

    # --- 1. COMANDO MANUAL SUBMIT ---
    @app_commands.command(name="manual_submit", description="Invia un record in revisione per conto di un altro utente (Solo Admin)")
    @app_commands.describe(player="L'utente che ha fatto il record", image="Lo screenshot del record")
    @app_commands.default_permissions(administrator=True)
    async def manual_submit(self, interaction: discord.Interaction, player: discord.Member, image: discord.Attachment):
        if interaction.user.id != config.MIO_ID:
            return await interaction.response.send_message("❌ Accesso negato.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        review_channel = self.bot.get_channel(config.REVIEW_CHANNEL_ID)

        if not review_channel:
            return await interaction.followup.send("❌ Errore: Canale di revisione non trovato.", ephemeral=True)

        view = ui_components.ReviewView()
        file_review = await image.to_file()

        await review_channel.send(
            content=f"New world record sent from {player.mention}",
            file=file_review,
            view=view
        )
        await interaction.followup.send(f"🥷 ✅ Operazione fantasma completata! Screenshot inviato in revisione per conto di {player.mention}.", ephemeral=True)

    # --- 2. COMANDO ADD ALIAS (MULTIPLO, APPIATTITO E CON SUPPORTO ALT UUID) ---
    @app_commands.command(name="add_alias", description="🔧 Unisce uno o più vecchi nomi o secondi account al nome principale (Solo Admin)")
    @app_commands.describe(vecchi_nomi="Nomi vecchi o Alt separati da virgola (es. m2xd, blaagoosb)", nuovo_nome="Il nome principale attuale (es. leva2k)")
    @app_commands.default_permissions(administrator=True)
    async def add_alias(self, interaction: discord.Interaction, vecchi_nomi: str, nuovo_nome: str):
        if interaction.user.id != config.MIO_ID:
            return await interaction.response.send_message("❌ Accesso negato.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        nuovo_nome = nuovo_nome.strip()
        lista_vecchi_nomi = [nome.strip().lower() for nome in vecchi_nomi.split(',') if nome.strip()]

        uuid_nuovo = await database_utils.get_mojang_uuid(nuovo_nome)

        async with database_utils.pool.acquire() as conn:
            # 1. Registra l'UUID del nome principale come is_main = TRUE e preserva le maiuscole
            if uuid_nuovo:
                await conn.execute("""
                    INSERT INTO player_uuids (uuid, main_name, last_known_name, is_main)
                    VALUES ($1, $2, $2, TRUE)
                    ON CONFLICT (uuid) DO UPDATE SET main_name = $2, last_known_name = $2, is_main = TRUE
                """, uuid_nuovo, nuovo_nome)

            await conn.execute("DELETE FROM Aliases WHERE LOWER(old_name) = LOWER($1)", nuovo_nome)
            await conn.execute(
                "INSERT INTO Aliases (old_name, new_name) VALUES ($1, $2) ON CONFLICT (old_name) DO UPDATE SET new_name = $2",
                nuovo_nome.lower(), nuovo_nome
            )

            for v_name in lista_vecchi_nomi:
                if v_name == nuovo_nome.lower():
                    continue

                # 2. Inserisce l'alias senza duplicati per maiuscole/minuscole e appiattisce le catene
                await conn.execute("DELETE FROM Aliases WHERE LOWER(old_name) = LOWER($1)", v_name)
                await conn.execute(
                    "INSERT INTO Aliases (old_name, new_name) VALUES ($1, $2) ON CONFLICT (old_name) DO UPDATE SET new_name = $2",
                    v_name, nuovo_nome
                )
                await database_utils.flatten_aliases_in_db(conn, v_name, nuovo_nome)

                # Aggiorna eventuali UUID che puntavano al vecchio nome principale
                await conn.execute(
                    "UPDATE player_uuids SET main_name = $1 WHERE LOWER(main_name) = LOWER($2)",
                    nuovo_nome, v_name
                )

                # 3. Se v_name esiste ancora su Mojang con un UUID diverso, è un Secondo Account (Alt)
                uuid_vecchio = await database_utils.get_mojang_uuid(v_name)
                if uuid_vecchio and uuid_vecchio != uuid_nuovo:
                    await conn.execute("""
                        INSERT INTO player_uuids (uuid, main_name, last_known_name, is_main)
                        VALUES ($1, $2, $3, FALSE)
                        ON CONFLICT (uuid) DO UPDATE SET main_name = $2, last_known_name = $3, is_main = FALSE
                    """, uuid_vecchio, nuovo_nome, v_name)

        await database_utils.load_aliases()
        await rankings.trigger_ranking_update(self.bot)

        nomi_formattati = ", ".join(f"`{n}`" for n in lista_vecchi_nomi)
        await interaction.followup.send(f"✅ Identità unite e catene appiattite! {nomi_formattati} ➔ **{nuovo_nome}**.", ephemeral=True)
        await database_utils.log_action(
            interaction.user.id,
            "ADD_ALIAS",
            f"Uniti '{vecchi_nomi}' in '{nuovo_nome}' (catene appiattite)"
        )

    # --- 3. COMANDO REMOVE ALIAS ---
    @app_commands.command(name="remove_alias", description="🗑️ Scollega un vecchio nome o secondo account dal database (Solo Admin)")
    @app_commands.describe(vecchio_nome="Seleziona o scrivi il vecchio nome da scollegare")
    @app_commands.autocomplete(vecchio_nome=alias_autocomplete)
    @app_commands.default_permissions(administrator=True)
    async def remove_alias(self, interaction: discord.Interaction, vecchio_nome: str):
        if interaction.user.id != config.MIO_ID:
            return await interaction.response.send_message("❌ Accesso negato.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        v_name = vecchio_nome.lower().strip()

        async with database_utils.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT new_name FROM Aliases WHERE LOWER(old_name) = $1", v_name)
            if not row:
                return await interaction.followup.send(f"⚠️ L'alias `{vecchio_nome}` non è presente nel database.", ephemeral=True)

            target_new_name = row['new_name']
            await conn.execute("DELETE FROM Aliases WHERE LOWER(old_name) = $1", v_name)
            await conn.execute("DELETE FROM player_uuids WHERE LOWER(last_known_name) = $1 AND is_main = FALSE", v_name)

        await database_utils.load_aliases()
        await rankings.trigger_ranking_update(self.bot)

        await interaction.followup.send(f"✅ Alias `{vecchio_nome}` rimosso (era unito a **{target_new_name}**) e classifiche aggiornate.", ephemeral=True)
        await database_utils.log_action(
            interaction.user.id,
            "REMOVE_ALIAS",
            f"Rimosso collegamento alias '{vecchio_nome}' (era unito a '{target_new_name}')"
        )

    # --- 4. COMANDO LIST ALIASES (CON PAGINAZIONE) ---
    @app_commands.command(name="list_aliases", description="📜 Mostra tutti gli alias attualmente registrati (Solo Admin)")
    @app_commands.default_permissions(administrator=True)
    async def list_aliases(self, interaction: discord.Interaction):
        if interaction.user.id != config.MIO_ID:
            return await interaction.response.send_message("❌ Accesso negato.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)

        grouped = {}
        for old_n in database_utils.ALIASES_CACHE.keys():
            final_main = database_utils.get_main_name(old_n)
            if old_n.lower() == final_main.lower():
                continue
            grouped.setdefault(final_main, []).append(old_n)

        if not grouped:
            return await interaction.followup.send("📭 Nessun alias registrato al momento.", ephemeral=True)

        lines = []
        for main_player in sorted(grouped.keys(), key=lambda x: x.lower()):
            olds = ", ".join(f"`{o}`" for o in sorted(grouped[main_player]))
            lines.append(f"▸ **{main_player}** ⬅️ {olds}")

        per_page = 20
        chunks = [lines[i:i + per_page] for i in range(0, len(lines), per_page)]

        pages = []
        for chunk in chunks:
            embed = discord.Embed(
                title=f"🔄 Alias Registrati ({len(grouped)} giocatori principali)",
                description="\n".join(chunk),
                color=discord.Color.blurple()
            )
            pages.append(embed)

        if len(pages) == 1:
            await interaction.followup.send(embed=pages[0], ephemeral=True)
        else:
            await interaction.followup.send(embed=pages[0], view=ui_components.PaginationView(pages), ephemeral=True)

    # --- 5. COMANDO RELOAD ALIASES ---
    @app_commands.command(name="reload_aliases", description="🔄 Ricarica la cache degli alias da Supabase (Solo Admin)")
    @app_commands.default_permissions(administrator=True)
    async def reload_aliases(self, interaction: discord.Interaction):
        if interaction.user.id != config.MIO_ID:
            return await interaction.response.send_message("❌ Accesso negato.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        await database_utils.load_aliases()
        await rankings.trigger_ranking_update(self.bot)
        await interaction.followup.send(f"✅ Sincronizzazione completata! Caricati {len(database_utils.ALIASES_CACHE)} alias nella memoria.", ephemeral=True)

    # --- 6. COMANDO SCAN UUID MANUALE ---
    @app_commands.command(name="scan_uuids", description="🔍 Forza la scansione immediata degli UUID da Mojang (Solo Admin)")
    @app_commands.default_permissions(administrator=True)
    async def scan_uuids(self, interaction: discord.Interaction):
        if interaction.user.id != config.MIO_ID:
            return await interaction.response.send_message("❌ Accesso negato.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send("⏳ Avvio scansione UUID su Mojang in corso... ti avviso appena ho finito!", ephemeral=True)

        cambi_rilevati = await database_utils.sync_all_uuids()

        if cambi_rilevati:
            await rankings.trigger_ranking_update(self.bot)
            report = "\n".join(cambi_rilevati)
            await interaction.followup.send(f"✅ **Scansione completata!** Trovati {len(cambi_rilevati)} cambi nome:\n{report}", ephemeral=True)
        else:
            await interaction.followup.send("✅ **Scansione completata!** Nessun giocatore nel database ha cambiato nome.", ephemeral=True)

async def setup(bot):
    await bot.add_cog(AdminCommands(bot))
