import asyncio
import discord
from discord.ext import commands
from discord.ui import View, Button, Select
from discord import app_commands
import psycopg
import json
import os
import random
import time

intents = discord.Intents.default()
intents.members = True
intents.voice_states = True

# Настройки берутся из переменных окружения (Render: Environment).
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(BASE_DIR, 'token.txt')
DATABASE_URL = os.getenv('DATABASE_URL', '').strip()

ROLE_ID = 1537150534580965491
CLOSEBAN_ROLE_ID = 1537150534580965492

VOICE_WAITING_ID = 1537151883997745304
VOICE_RADIANT_ID = 1537151368232566895
VOICE_DIRE_ID = 1537151388339929148

RANK_EMOJIS_DOTA = {
    'herald':    '<:Emoticon_Ranked_Herald:1538129291408048149>',
    'guardian':  '<:Emoticon_Ranked_Guardian:1538129270965145692>',
    'crusader':  '<:Emoticon_Ranked_Crusader:1538129251411165186>',
    'archon':    '<:Emoticon_Ranked_Archon:1538129230171480136>',
    'legend':    '<:Emoticon_Ranked_Legend:1538129208671473694>',
    'ancient':   '<:Emoticon_Ranked_Ancient:1538129173439324270>',
    'divine':    '<:Emoticon_Ranked_Divine:1538129146897498142>',
    'immortal':  '<:Emoticon_Ranked_Immortal:1538129117851947089>',
}

RANK_RANGES_DOTA = [
    (0,    769,   'herald'),
    (770,  1539,  'guardian'),
    (1540, 2309,  'crusader'),
    (2310, 3079,  'archon'),
    (3080, 3849,  'legend'),
    (3850, 4619,  'ancient'),
    (4620, 5420,  'divine'),
    (5421, 15000, 'immortal'),
]

SEPARATOR_DOT = '❄️'

# Новогодние цвета
RED = 0xC0392B
GREEN = 0x1E8449
GOLD = 0xF1C40F
ICE = 0x85C1E9

POSITIONS = {
    'pos1': 'Легкая линия',
    'pos2': 'Мид',
    'pos3': 'Сложная линия',
    'pos4': 'Частичная поддержка',
    'pos5': 'Полная поддержка'
}
POS_EMOJIS = {'pos1': '🎅', 'pos2': '⭐', 'pos3': '🎄', 'pos4': '🦌', 'pos5': '⛄'}


def empty_players():
    return {pos: [] for pos in POSITIONS}


# ---------------- База данных: PostgreSQL / Supabase ----------------


def get_db():
    'Открывает соединение с PostgreSQL. Пароль хранится только в DATABASE_URL.'
    if not DATABASE_URL:
        raise RuntimeError("Не задана переменная окружения DATABASE_URL")
    if "[YOUR-DATABASE-PASSWORD]" in DATABASE_URL:
        raise RuntimeError("В DATABASE_URL не заменён placeholder [YOUR-DATABASE-PASSWORD]")
    # Supabase pooler (порт 6543) работает в transaction mode.
    # Отключаем server-side prepared statements для совместимости с pooler.
    return psycopg.connect(DATABASE_URL, sslmode="require", prepare_threshold=None)


def query(sql, params=()):
    'Выполняет запрос и возвращает строки в прежнем tuple-формате.'
    conn = get_db()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(sql.replace("?", "%s"), params)
                if cur.description is None:
                    return []
                return cur.fetchall()
    finally:
        conn.close()


def init_db():
    'Создаёт таблицы и добавляет недостающие поля в существующей базе.'
    query('''CREATE TABLE IF NOT EXISTS clos (
        clos_id TEXT PRIMARY KEY, number INTEGER, time TEXT, creator TEXT,
        creator_id TEXT, locked INTEGER DEFAULT 0, balanced INTEGER DEFAULT 0,
        channel_id TEXT, message_id TEXT, balance_message_id TEXT,
        teams_radiant TEXT, teams_dire TEXT)''')
    query('''CREATE TABLE IF NOT EXISTS clos_players (
        clos_id TEXT, pos_key TEXT, user_id TEXT,
        PRIMARY KEY (clos_id, pos_key, user_id))''')
    query('''CREATE TABLE IF NOT EXISTS mmr_dota (
        user_id TEXT PRIMARY KEY, mmr INTEGER)''')
    query('''CREATE TABLE IF NOT EXISTS closeban (
        user_id TEXT PRIMARY KEY, until DOUBLE PRECISION, reason TEXT,
        banned_by TEXT, banned_by_name TEXT, banned_at DOUBLE PRECISION)''')

    # Безопасные миграции: PostgreSQL поддерживает IF NOT EXISTS.
    for statement in (
        "ALTER TABLE clos ADD COLUMN IF NOT EXISTS balanced INTEGER DEFAULT 0",
        "ALTER TABLE clos ADD COLUMN IF NOT EXISTS balance_message_id TEXT",
        "ALTER TABLE clos ADD COLUMN IF NOT EXISTS teams_radiant TEXT",
        "ALTER TABLE clos ADD COLUMN IF NOT EXISTS teams_dire TEXT",
        "ALTER TABLE closeban ADD COLUMN IF NOT EXISTS banned_by TEXT",
        "ALTER TABLE closeban ADD COLUMN IF NOT EXISTS banned_by_name TEXT",
        "ALTER TABLE closeban ADD COLUMN IF NOT EXISTS banned_at DOUBLE PRECISION",
    ):
        query(statement)


def load_clos_data():
    data = {}
    rows = query('''SELECT clos_id, number, time, creator, creator_id, locked, balanced,
        channel_id, message_id, balance_message_id, teams_radiant, teams_dire FROM clos''')
    for row in rows:
        data[row[0]] = {
            'number': row[1], 'time': row[2], 'creator': row[3], 'creator_id': row[4],
            'locked': bool(row[5]), 'balanced': bool(row[6]), 'channel_id': row[7],
            'message_id': row[8], 'balance_message_id': row[9],
            'teams': {
                'radiant': json.loads(row[10]) if row[10] else {},
                'dire': json.loads(row[11]) if row[11] else {}
            },
            'players': empty_players()
        }
    for clos_id, pos_key, user_id in query("SELECT clos_id, pos_key, user_id FROM clos_players"):
        if clos_id in data and pos_key in data[clos_id]['players']:
            data[clos_id]['players'][pos_key].append(user_id)
    return data


def save_clos(clos_id, clos):
    conn = get_db()
    try:
        with conn:
            conn.execute('''INSERT INTO clos
                (clos_id, number, time, creator, creator_id, locked, balanced,
                 channel_id, message_id, balance_message_id, teams_radiant, teams_dire)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (clos_id) DO UPDATE SET
                    number = EXCLUDED.number, time = EXCLUDED.time,
                    creator = EXCLUDED.creator, creator_id = EXCLUDED.creator_id,
                    locked = EXCLUDED.locked, balanced = EXCLUDED.balanced,
                    channel_id = EXCLUDED.channel_id, message_id = EXCLUDED.message_id,
                    balance_message_id = EXCLUDED.balance_message_id,
                    teams_radiant = EXCLUDED.teams_radiant, teams_dire = EXCLUDED.teams_dire''',
                (clos_id, clos['number'], clos['time'], clos['creator'], clos['creator_id'],
                 int(clos['locked']), int(clos['balanced']), clos['channel_id'],
                 clos.get('message_id'), clos.get('balance_message_id'),
                 json.dumps(clos['teams']['radiant']), json.dumps(clos['teams']['dire'])))
            conn.execute("DELETE FROM clos_players WHERE clos_id = %s", (clos_id,))
            for pos_key, players in clos['players'].items():
                for user_id in players:
                    conn.execute("INSERT INTO clos_players (clos_id, pos_key, user_id) VALUES (%s, %s, %s)",
                                 (clos_id, pos_key, user_id))
    finally:
        conn.close()


def save_mmr_dota(user_id, mmr):
    query("INSERT INTO mmr_dota (user_id, mmr) VALUES (?, ?) "
          "ON CONFLICT (user_id) DO UPDATE SET mmr = EXCLUDED.mmr", (str(user_id), mmr))


def get_user_mmr_dota(user_id):
    rows = query("SELECT mmr FROM mmr_dota WHERE user_id = ?", (str(user_id),))
    return rows[0][0] if rows else None


def is_user_banned(user_id):
    rows = query("SELECT until, reason, banned_by, banned_by_name, banned_at FROM closeban WHERE user_id = ?",
                 (str(user_id),))
    if rows and rows[0][0] > time.time():
        row = rows[0]
        return True, {'until': row[0], 'reason': row[1] or "Не указана", 'banned_by': row[2],
                      'banned_by_name': row[3] or "Неизвестно", 'banned_at': row[4]}
    return False, None


# ---------------- Помощники ----------------

def fmt_time(ts):
    return time.strftime('%H:%M %d.%m.%Y', time.localtime(ts))


def has_manager_role(user: discord.Member) -> bool:
    # Нужная роль ИЛИ права администратора сервера
    return user.guild_permissions.administrator or any(r.id == ROLE_ID for r in user.roles)


def get_rank_emoji_dota(mmr):
    if not mmr:
        return ''
    for min_mmr, max_mmr, rank_key in RANK_RANGES_DOTA:
        if min_mmr <= mmr <= max_mmr:
            return RANK_EMOJIS_DOTA[rank_key]
    return RANK_EMOJIS_DOTA['immortal']


def find_player_in_clos(clos, user_id):
    for pos_key, players in clos['players'].items():
        if user_id in players:
            return pos_key
    return None


def get_player_team(clos, user_id):
    if not clos.get('balanced'):
        return None
    for team in ['radiant', 'dire']:
        if user_id in clos['teams'][team].values():
            return team
    return None


def format_player_line(user_id):
    rank = get_rank_emoji_dota(get_user_mmr_dota(user_id))
    return ' '.join(p for p in [rank, SEPARATOR_DOT, f"<@{user_id}>"] if p)


def create_balance_embed(clos, title_suffix=""):
    embed = discord.Embed(
        title=f"🎄 Балансировка Клоз #{clos['number']}{title_suffix}",
        description=f"**⏰ Время:** {clos['time']}\n\n🔒 Запись закрыта!",
        color=GREEN
    )
    stats = {}
    for team, title in [('radiant', '🎄 Radiant'), ('dire', '🎅 Dire')]:
        lines, total, count = [], 0, 0
        for pos_key, pos_name in POSITIONS.items():
            uid = clos['teams'][team].get(pos_key)
            if uid:
                mmr = get_user_mmr_dota(uid) or 0
                total += mmr
                count += 1
                lines.append(f"<@{uid}> {get_rank_emoji_dota(mmr)} — {pos_name}")
        avg = round(total / count) if count else 0
        stats[team] = (total, count, avg)
        embed.add_field(name=f"{title} | Средний MMR: {avg}",
                        value='\n'.join(lines) or "*Пусто*", inline=True)

    r_total, r_count, r_avg = stats['radiant']
    d_total, d_count, d_avg = stats['dire']
    embed.add_field(
        name="🎁 Статистика",
        value=f"Всего игроков: {r_count + d_count}\n"
              f"Radiant: {r_count} игроков, сумма {r_total} MMR\n"
              f"Dire: {d_count} игроков, сумма {d_total} MMR\n"
              f"Разница среднего: {abs(r_avg - d_avg)} MMR",
        inline=False
    )
    embed.add_field(name="🛷 Перемещение", value="Используйте кнопку **【Переместить】**", inline=False)
    return embed


async def update_all_clos_messages(clos_id, clos=None, balance_suffix=""):
    clos = clos or load_clos_data().get(clos_id)
    if not clos:
        return
    channel = bot.get_channel(int(clos['channel_id']))
    if not channel:
        return

    if clos.get('message_id'):
        try:
            message = await channel.fetch_message(int(clos['message_id']))
            view = ClosView(clos_id, locked=clos.get('locked', False))
            await message.edit(embed=view.create_embed(clos), view=view)
        except Exception as e:
            print(f"Ошибка обновления embed записи: {e}")

    if clos.get('balanced') and clos.get('balance_message_id'):
        try:
            message = await channel.fetch_message(int(clos['balance_message_id']))
            await message.edit(embed=create_balance_embed(clos, balance_suffix))
        except Exception as e:
            print(f"Ошибка обновления баланса: {e}")


async def update_all_clos_messages_for_user(user_id):
    for clos_id, clos in load_clos_data().items():
        if find_player_in_clos(clos, str(user_id)):
            await update_all_clos_messages(clos_id, clos=clos)


# ---------------- Кнопки ----------------

class PositionButton(Button):
    def __init__(self, clos_id, position_key, style, disabled=False):
        super().__init__(
            label=position_key[-1],
            emoji=POS_EMOJIS[position_key],
            style=style,
            custom_id=f"pos_{position_key}_{clos_id}",
            disabled=disabled,
            row=0
        )
        self.position_key = position_key

    async def callback(self, interaction: discord.Interaction):
        clos_id = self.view.clos_id
        clos = load_clos_data().get(clos_id)

        if not clos:
            await interaction.response.send_message("❌ Этот клоз больше не существует!", ephemeral=True)
            return
        if clos.get('locked'):
            await interaction.response.send_message("🔒 Запись на этот клоз закрыта!", ephemeral=True)
            return

        user_id = str(interaction.user.id)
        banned, ban_info = is_user_banned(user_id)
        if banned:
            await interaction.response.send_message(
                f"🚫 Вы забанены на клозы до **{fmt_time(ban_info['until'])}**!\n"
                f"Причина: **{ban_info['reason']}**", ephemeral=True)
            return

        current_pos = find_player_in_clos(clos, user_id)

        if current_pos != self.position_key and len(clos['players'][self.position_key]) >= 2:
            await interaction.response.send_message(
                f"❌ На позицию **{POSITIONS[self.position_key]}** уже записано 2 человека!", ephemeral=True)
            return

        if current_pos:
            clos['players'][current_pos].remove(user_id)
        if current_pos != self.position_key:
            clos['players'][self.position_key].append(user_id)
        save_clos(clos_id, clos)

        await interaction.response.defer()
        await update_all_clos_messages(clos_id, clos=clos)


class CreatorButton(Button):
    """Общая основа для кнопок, доступных только создателю клоза."""
    def __init__(self, clos_id, action, label, emoji, style, row):
        super().__init__(label=label, emoji=emoji, style=style,
                         custom_id=f"{action}_{clos_id}", row=row)
        self.clos_id = clos_id
        self.action = action

    async def callback(self, interaction: discord.Interaction):
        clos = load_clos_data().get(self.clos_id)
        if not clos:
            await interaction.response.send_message("❌ Клоз не найден!", ephemeral=True)
            return
        if str(interaction.user.id) != clos.get('creator_id'):
            await interaction.response.send_message("❌ Эта кнопка только для создателя клоза!", ephemeral=True)
            return

        total = sum(len(p) for p in clos['players'].values())

        if self.action == 'balance':
            await interaction.response.defer()
            await run_balance(interaction, self.clos_id)
        elif self.action == 'move':
            await interaction.response.defer()
            await run_move(interaction, self.clos_id)
        elif self.action == 'end':
            await interaction.response.defer()
            await run_end_clos(interaction, self.clos_id)
        elif self.action == 'swap':
            if total < 2:
                await interaction.response.send_message("❌ Нужно минимум 2 игрока!", ephemeral=True)
                return
            await interaction.response.send_message(
                "🎁 Выберите двух игроков для обмена:", view=SwapView(self.clos_id), ephemeral=True)
        elif self.action == 'unregister':
            await interaction.response.send_message(
                "Выберите игрока для отписки:", view=UnregisterView(self.clos_id), ephemeral=True)
        elif self.action == 'lobby':
            password = ''.join(str(random.randint(0, 9)) for _ in range(4))
            embed = discord.Embed(
                title=f"🎅 Лобби Клоз #{clos['number']}",
                description=f"**Название:** {clos['creator']}{clos['number']}\n"
                            f"**Пароль:** `{password}`\n"
                            f"**Сервер:** Западная Европа\n"
                            f"**Режим:** Captain's Mode",
                color=RED)
            await interaction.response.send_message(embed=embed)


class ClosView(View):
    def __init__(self, clos_id, locked=False):
        super().__init__(timeout=None)
        self.clos_id = clos_id

        red, green = discord.ButtonStyle.red, discord.ButtonStyle.green
        gray, blue = discord.ButtonStyle.gray, discord.ButtonStyle.blurple

        for pos_key, style in zip(POSITIONS, [red, green, red, green, red]):
            self.add_item(PositionButton(clos_id, pos_key, style, disabled=locked))

        for action, label, emoji, style, row in [
            ('balance', 'Начать клоз', '🎄', green, 1),
            ('swap', 'Поменять', '🎁', blue, 1),
            ('move', 'Переместить', '🛷', blue, 1),
            ('end', 'Конец клоза', '🎆', red, 2),
            ('unregister', 'Отписать', '🌨️', gray, 2),
            ('lobby', 'Создать лобби', '🔔', gray, 2),
        ]:
            self.add_item(CreatorButton(clos_id, action, label, emoji, style, row))

    def create_embed(self, clos):
        total = sum(len(clos['players'][p]) for p in POSITIONS)
        description = f"**⏰ Время:** {clos['time']}\n**🎁 Участников:** {total}\n"
        if total < 10:
            description += f"Для начала игры необходимо ещё {10 - total} игроков!\n\n"
        else:
            description += "🎉 Все игроки набраны!\n\n"
        if clos.get('locked'):
            description += "🔒 ЗАПИСЬ ЗАКРЫТА\n"

        embed = discord.Embed(title=f"🎄 Новогодний клоз Dota 2 #{clos['number']} 🎄",
                              description=description, color=RED)
        for pos_key, label in POSITIONS.items():
            lines = [format_player_line(uid) for uid in clos['players'][pos_key]]
            embed.add_field(name=f"{POS_EMOJIS[pos_key]} {pos_key[-1]} — {label}",
                            value='\n'.join(lines) or "*Нет зарегистрированных игроков*", inline=False)
        embed.set_footer(text=f"❄️ Всего записано: {total}/10 | Создал: {clos['creator']}")
        return embed


# ---------------- Выпадающие списки ----------------

def player_options(clos_id):
    clos = load_clos_data().get(clos_id)
    options = []
    if not clos:
        return options
    for pos_key, players in clos['players'].items():
        for user_id in players:
            member = bot.get_user(int(user_id))
            name = member.display_name if member else f"ID:{user_id}"
            team = get_player_team(clos, user_id)
            if team:
                name += f" [{'R' if team == 'radiant' else 'D'}]"
            options.append(discord.SelectOption(
                label=name[:100], value=user_id, description=POSITIONS[pos_key],
                emoji=get_rank_emoji_dota(get_user_mmr_dota(user_id)) or None))
    return options[:25]


class SwapSelect(Select):
    def __init__(self, clos_id, placeholder, custom_id):
        super().__init__(placeholder=placeholder, options=player_options(clos_id), custom_id=custom_id)
        self.clos_id = clos_id

    async def callback(self, interaction: discord.Interaction):
        self.view.selected[self.custom_id] = self.values[0]
        user1 = self.view.selected.get('swap1')
        user2 = self.view.selected.get('swap2')

        if not (user1 and user2):
            await interaction.response.defer()
        elif user1 == user2:
            await interaction.response.send_message("❌ Выберите двух разных игроков!", ephemeral=True)
        else:
            await interaction.response.defer()
            await run_swap(interaction, self.clos_id, user1, user2)


class SwapView(View):
    def __init__(self, clos_id):
        super().__init__(timeout=60)
        self.selected = {}
        self.add_item(SwapSelect(clos_id, "Первый игрок", "swap1"))
        self.add_item(SwapSelect(clos_id, "Второй игрок", "swap2"))


class UnregisterSelect(Select):
    def __init__(self, clos_id):
        options = player_options(clos_id) or [discord.SelectOption(label="Нет игроков", value="none")]
        super().__init__(placeholder="Выберите игрока для отписки", options=options)
        self.clos_id = clos_id

    async def callback(self, interaction: discord.Interaction):
        user_id = self.values[0]
        clos = load_clos_data().get(self.clos_id)
        pos_key = find_player_in_clos(clos, user_id) if clos else None

        if not pos_key:
            await interaction.response.send_message("❌ Игрок не найден!", ephemeral=True)
            return

        clos['players'][pos_key].remove(user_id)
        if clos.get('balanced'):
            for team in ['radiant', 'dire']:
                for pk, uid in clos['teams'][team].items():
                    if uid == user_id:
                        clos['teams'][team][pk] = None
            if sum(len(p) for p in clos['players'].values()) < 10:
                clos['balanced'] = False
                clos['locked'] = False
        save_clos(self.clos_id, clos)

        await interaction.response.send_message(
            f"🌨️ <@{user_id}> отписан с позиции **{POSITIONS[pos_key]}**", ephemeral=True)
        await update_all_clos_messages(self.clos_id)


class UnregisterView(View):
    def __init__(self, clos_id):
        super().__init__(timeout=60)
        self.add_item(UnregisterSelect(clos_id))


# ---------------- Действия ----------------

async def run_balance(interaction: discord.Interaction, clos_id):
    clos = load_clos_data().get(clos_id)
    if not clos:
        return

    all_players = [{'id': uid, 'mmr': get_user_mmr_dota(uid) or 0, 'pos': pos}
                   for pos, players in clos['players'].items() for uid in players]

    if len(all_players) < 2:
        await interaction.followup.send("❌ Минимум 2 игрока!", ephemeral=True)
        return

    no_mmr = [p for p in all_players if p['mmr'] == 0]
    if no_mmr:
        await interaction.followup.send(
            "❌ Нет MMR у:\n" + '\n'.join(f"• <@{p['id']}>" for p in no_mmr) + "\n\nИспользуйте `/ммр`",
            ephemeral=True)
        return

    teams = {'radiant': {}, 'dire': {}}
    sums = {'radiant': 0, 'dire': 0}
    for pos_key in POSITIONS:
        players = sorted((p for p in all_players if p['pos'] == pos_key),
                         key=lambda p: p['mmr'], reverse=True)
        # сильный игрок идёт в команду с меньшей суммой MMR
        order = ['radiant', 'dire'] if sums['radiant'] <= sums['dire'] else ['dire', 'radiant']
        for i, team in enumerate(order):
            player = players[i] if i < len(players) else None
            teams[team][pos_key] = player['id'] if player else None
            if player:
                sums[team] += player['mmr']

    clos['balanced'] = True
    clos['locked'] = True
    clos['teams'] = teams
    save_clos(clos_id, clos)

    await set_clos_voice_permissions(interaction.guild, clos)

    message = await interaction.followup.send(embed=create_balance_embed(clos), wait=True)
    clos['balance_message_id'] = str(message.id)
    save_clos(clos_id, clos)

    await update_all_clos_messages(clos_id, clos=clos)


async def set_clos_voice_permissions(guild, clos, remove=False):
    for team, channel_id in [('radiant', VOICE_RADIANT_ID), ('dire', VOICE_DIRE_ID)]:
        channel = guild.get_channel(channel_id)
        if not channel:
            continue
        for user_id in clos['teams'].get(team, {}).values():
            member = guild.get_member(int(user_id)) if user_id else None
            if not member:
                continue
            try:
                if remove:
                    overwrite = channel.overwrites_for(member)
                    overwrite.view_channel = None
                    overwrite.connect = None
                    await channel.set_permissions(
                        member, overwrite=None if overwrite.is_empty() else overwrite)
                else:
                    await channel.set_permissions(member, view_channel=True, connect=True)
            except Exception as e:
                print(f"[VOICE-PERMISSIONS] Ошибка для {member.display_name}: {e}")


async def move_members(members, channel):
    moved, not_voice, errors = [], [], []
    for member in members:
        if not (member.voice and member.voice.channel):
            not_voice.append(member)
            continue
        try:
            await member.move_to(channel)
            moved.append(member)
        except discord.Forbidden:
            errors.append(f"<@{member.id}>: нет прав")
        except Exception as e:
            errors.append(f"<@{member.id}>: {e}")
    return moved, not_voice, errors


def team_members(guild, clos):
    """Списки участников (radiant, dire). Без баланса все идут в первый список."""
    if clos.get('balanced'):
        ids = [clos['teams']['radiant'].values(), clos['teams']['dire'].values()]
    else:
        ids = [[u for players in clos['players'].values() for u in players], []]
    return [[m for m in (guild.get_member(int(u)) for u in group if u) if m] for group in ids]


def add_list(embed, name, members, inline=False):
    if members:
        embed.add_field(name=f"{name} ({len(members)})",
                        value='\n'.join(format_player_line(m.id) for m in members), inline=inline)


async def run_move(interaction: discord.Interaction, clos_id):
    clos = load_clos_data().get(clos_id)
    if not clos:
        return

    channels = [bot.get_channel(VOICE_RADIANT_ID), bot.get_channel(VOICE_DIRE_ID)]
    if not all(channels):
        await interaction.followup.send("❌ Не найдены каналы!", ephemeral=True)
        return

    embed = discord.Embed(title=f"🛷 Перемещение Клоз #{clos['number']}", color=ICE)
    missing, errors = [], []
    for name, members, channel in zip(['🎄 Radiant', '🎅 Dire'],
                                      team_members(interaction.guild, clos), channels):
        moved, not_voice, errs = await move_members(members, channel)
        add_list(embed, name, moved, inline=True)
        missing += not_voice
        errors += errs

    add_list(embed, "⚠️ Не в войсе", missing)
    if errors:
        embed.add_field(name=f"❌ Ошибки ({len(errors)})", value='\n'.join(errors), inline=False)
        embed.set_footer(text="💡 Проверьте иерархию ролей")

    content = None
    if missing:
        content = "🔔 " + " ".join(m.mention for m in missing) + "\nКлоз начинается! Зайдите в голосовой канал! 🎄"
    await interaction.followup.send(content=content, embed=embed)


async def run_end_clos(interaction: discord.Interaction, clos_id):
    clos = load_clos_data().get(clos_id)
    if not clos:
        return

    waiting = bot.get_channel(VOICE_WAITING_ID)
    if not waiting:
        await interaction.followup.send("❌ Не найден канал ожидания!", ephemeral=True)
        return

    first, second = team_members(interaction.guild, clos)
    await set_clos_voice_permissions(interaction.guild, clos, remove=True)

    # сначала открываем клоз, чтобы авто-перемещение не вернуло игроков в команды
    clos['balanced'] = False
    clos['locked'] = False
    clos['teams'] = {'radiant': {}, 'dire': {}}
    save_clos(clos_id, clos)

    moved, missing, errors = await move_members(first + second, waiting)
    await update_all_clos_messages(clos_id, clos=clos)

    embed = discord.Embed(title=f"🎆 Клоз #{clos['number']} завершён!",
                          description="Все игроки возвращены в канал ожидания. Запись открыта снова. 🎄",
                          color=RED)
    add_list(embed, "✅ Перемещены", moved)
    add_list(embed, "⚠️ Не в войсе", missing)
    if errors:
        embed.add_field(name=f"❌ Ошибки ({len(errors)})", value='\n'.join(errors), inline=False)

    content = None
    if missing:
        content = "🔔 " + " ".join(m.mention for m in missing) + "\nКлоз закончен! Возвращайтесь в канал ожидания!"
    await interaction.followup.send(content=content, embed=embed)


async def run_swap(interaction: discord.Interaction, clos_id, user1, user2):
    clos = load_clos_data().get(clos_id)
    if not clos:
        return
    pos1 = find_player_in_clos(clos, user1)
    pos2 = find_player_in_clos(clos, user2)
    if not pos1 or not pos2:
        await interaction.followup.send("❌ Один из игроков не в клозе!", ephemeral=True)
        return

    team1 = get_player_team(clos, user1)
    team2 = get_player_team(clos, user2)
    swap = {user1: user2, user2: user1}
    # забираем доступ к войсам по старым составам, потом выдадим по новым
    if clos.get('balanced'):
        await set_clos_voice_permissions(interaction.guild, clos, remove=True)

    clos['players'] = {pos: [swap.get(u, u) for u in players] for pos, players in clos['players'].items()}
    if clos.get('balanced'):
        clos['teams'] = {t: {pos: swap.get(u, u) for pos, u in slots.items()}
                         for t, slots in clos['teams'].items()}
    save_clos(clos_id, clos)

    if clos.get('balanced'):
        await set_clos_voice_permissions(interaction.guild, clos)

    label1 = f" ({team1.title()})" if team1 else ""
    label2 = f" ({team2.title()})" if team2 else ""
    embed = discord.Embed(
        title=f"🎁 Обмен позициями Клоз #{clos['number']}",
        description=f"<@{user1}>{label1} ↔️ <@{user2}>{label2}\n\n"
                    f"<@{user1}>: {POSITIONS[pos1]} → {POSITIONS[pos2]}\n"
                    f"<@{user2}>: {POSITIONS[pos2]} → {POSITIONS[pos1]}",
        color=GOLD)
    await interaction.followup.send(embed=embed)
    await update_all_clos_messages(clos_id, clos=clos, balance_suffix=" (обновлено)")


# ---------------- Бот ----------------

class ClosBot(commands.Bot):
    async def _handle_http_health(self, reader, writer):
        """Минимальный HTTP endpoint для проверки Render Web Service."""
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=10)
            if not request_line:
                return

            # Читаем и пропускаем HTTP-заголовки до пустой строки.
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=10)
                if line in (b"\r\n", b"\n", b""):
                    break

            path_parts = request_line.decode("latin-1", errors="replace").split()
            path = path_parts[1] if len(path_parts) >= 2 else "/"
            body = ("OK\n" if path == "/health" else "Discord bot is running\n").encode()
            response = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/plain; charset=utf-8\r\n"
                + f"Content-Length: {len(body)}\r\n".encode()
                + b"Connection: close\r\n\r\n"
                + body
            )
            writer.write(response)
            await writer.drain()
        except (asyncio.TimeoutError, ConnectionError, OSError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass

    async def setup_hook(self):
        # Render Web Service требует, чтобы приложение слушало PORT.
        # Этот лёгкий HTTP endpoint не мешает Discord Gateway.
        port = int(os.getenv("PORT", "10000"))
        self._health_server = await asyncio.start_server(
            self._handle_http_health, host="0.0.0.0", port=port
        )
        print(f"🌐 HTTP health server слушает порт {port}")

        # выполняется один раз при запуске
        init_db()
        query("UPDATE clos SET balanced = 0, locked = 0, teams_radiant = '{}', teams_dire = '{}' "
              "WHERE balanced = 1 OR locked = 1")
        for clos_id in load_clos_data():
            self.add_view(ClosView(clos_id))
        try:
            synced = await self.tree.sync()
            print(f"🔄 Синхронизировано {len(synced)} slash-команд")
        except Exception as e:
            print(f"❌ Ошибка синхронизации: {e}")


bot = ClosBot(command_prefix=commands.when_mentioned, intents=intents)


async def require_manager(interaction):
    if has_manager_role(interaction.user):
        return True
    await interaction.response.send_message("❌ У вас нет нужной роли!", ephemeral=True)
    return False


@bot.tree.command(name="closeban", description="Забанить игрока на клозы")
@app_commands.describe(игрок="Игрок для бана", время="Время бана (например: 30m, 2h, 1d, 1w)", причина="Причина бана")
async def closeban(interaction: discord.Interaction, игрок: discord.Member, время: str, причина: str = "Не указана"):
    if not await require_manager(interaction):
        return

    time_str = время.lower().strip()
    multipliers = {'m': 60, 'h': 3600, 'd': 86400, 'w': 604800}
    if not (time_str[:-1].isdecimal() and time_str[-1:] in multipliers):
        await interaction.response.send_message(
            "❌ Неверный формат времени! Используйте: `30m`, `2h`, `1d`, `1w`", ephemeral=True)
        return

    until = time.time() + int(time_str[:-1]) * multipliers[time_str[-1]]
    query('''INSERT INTO closeban
        (user_id, until, reason, banned_by, banned_by_name, banned_at) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (user_id) DO UPDATE SET until = EXCLUDED.until, reason = EXCLUDED.reason,
        banned_by = EXCLUDED.banned_by, banned_by_name = EXCLUDED.banned_by_name, banned_at = EXCLUDED.banned_at''',
        (str(игрок.id), until, причина, str(interaction.user.id), interaction.user.display_name, time.time()))

    role = interaction.guild.get_role(CLOSEBAN_ROLE_ID)
    if role:
        try:
            await игрок.add_roles(role)
        except discord.Forbidden:
            pass

    await interaction.response.send_message(
        f"🚫 **{игрок.mention}** забанен на клозы до **{fmt_time(until)}** ({время})\n"
        f"Причина: **{причина}**\nВыдал: **{interaction.user.mention}**", ephemeral=True)


@bot.tree.command(name="closeunban", description="Разбанить игрока на клозы")
@app_commands.describe(игрок="Игрок для разбана")
async def closeunban(interaction: discord.Interaction, игрок: discord.Member):
    if not await require_manager(interaction):
        return
    query("DELETE FROM closeban WHERE user_id = ?", (str(игрок.id),))
    role = interaction.guild.get_role(CLOSEBAN_ROLE_ID)
    if role:
        try:
            await игрок.remove_roles(role)
        except discord.Forbidden:
            pass
    await interaction.response.send_message(f"🎁 **{игрок.mention}** разбанен на клозы!", ephemeral=True)


@bot.tree.command(name="closebaninfo", description="Информация о бане игрока")
@app_commands.describe(игрок="Игрок для проверки")
async def closebaninfo(interaction: discord.Interaction, игрок: discord.Member):
    banned, info = is_user_banned(игрок.id)
    if not banned:
        rows = query("SELECT until FROM closeban WHERE user_id = ?", (str(игрок.id),))
        text = (f"не забанен (бан истёк **{fmt_time(rows[0][0])}**)" if rows
                else "не имеет банов на клозы!")
        await interaction.response.send_message(f"✅ **{игрок.mention}** {text}", ephemeral=True)
        return

    remaining = info['until'] - time.time()
    embed = discord.Embed(title="🌨️ Информация о бане", description=f"**Игрок:** {игрок.mention}", color=RED)
    embed.add_field(name="Причина", value=info['reason'], inline=False)
    embed.add_field(name="Забанен", value=fmt_time(info['banned_at']), inline=True)
    embed.add_field(name="Истекает", value=fmt_time(info['until']), inline=True)
    embed.add_field(name="Осталось", value=f"{int(remaining // 3600)}ч {int(remaining % 3600 // 60)}м", inline=True)
    embed.add_field(name="Выдал", value=f"**{info['banned_by_name']}** (<@{info['banned_by']}>)", inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="closebanlist", description="Список забаненных игроков")
async def closebanlist(interaction: discord.Interaction):
    if not await require_manager(interaction):
        return
    rows = query("SELECT user_id, until, reason, banned_by_name FROM closeban WHERE until > ?", (time.time(),))
    if not rows:
        await interaction.response.send_message("✅ Нет активных банов на клозы!", ephemeral=True)
        return

    lines = []
    for user_id, until, reason, by in rows:
        remaining = until - time.time()
        lines.append(f"• <@{user_id}> — до **{fmt_time(until)}** "
                     f"({int(remaining // 3600)}ч {int(remaining % 3600 // 60)}м) | "
                     f"Причина: *{reason}* | Выдал: **{by}**")
    embed = discord.Embed(title="🌨️ Список забаненных на клозы",
                          description='\n'.join(lines)[:4096], color=RED)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="dota2", description="Создать клоз Dota 2")
@app_commands.describe(время="Время начала клоза")
async def dota2(interaction: discord.Interaction, время: str):
    if not await require_manager(interaction):
        return

    number = len(load_clos_data()) + 1
    clos_id = f"clos_{number}_{interaction.id}"
    clos = {
        'number': number, 'time': время,
        'creator': interaction.user.display_name, 'creator_id': str(interaction.user.id),
        'locked': False, 'balanced': False, 'teams': {'radiant': {}, 'dire': {}},
        'channel_id': str(interaction.channel_id), 'message_id': None,
        'balance_message_id': None, 'players': empty_players()
    }
    save_clos(clos_id, clos)

    view = ClosView(clos_id)
    await interaction.response.send_message(embed=view.create_embed(clos), view=view)
    message = await interaction.original_response()

    clos = load_clos_data()[clos_id]  # кто-то уже мог записаться
    clos['message_id'] = str(message.id)
    save_clos(clos_id, clos)


@bot.tree.command(name="ммр", description="Записать/обновить MMR Dota 2")
@app_commands.describe(игрок="Игрок", значение="MMR от 1 до 15000")
async def ммр(interaction: discord.Interaction, игрок: discord.Member,
              значение: app_commands.Range[int, 1, 15000]):
    if not await require_manager(interaction):
        return

    old = get_user_mmr_dota(игрок.id)
    save_mmr_dota(игрок.id, значение)
    rank = get_rank_emoji_dota(значение)

    if old:
        text = f"🎁 **{игрок.mention}**: {get_rank_emoji_dota(old)} {old} → {rank} **{значение}**"
    else:
        text = f"🎄 **{игрок.mention}**: {rank} **{значение}**"
    await interaction.response.send_message(text, ephemeral=True)
    await update_all_clos_messages_for_user(игрок.id)


@bot.tree.command(name="все_ммр", description="Рейтинг MMR")
async def все_ммр(interaction: discord.Interaction):
    rows = query("SELECT user_id, mmr FROM mmr_dota ORDER BY mmr DESC")
    if not rows:
        await interaction.response.send_message("❌ Нет данных", ephemeral=True)
        return
    lines = [f"{get_rank_emoji_dota(mmr)} {SEPARATOR_DOT} <@{uid}>: **{mmr}** MMR" for uid, mmr in rows]
    embed = discord.Embed(title="🏆🎄 Новогодний рейтинг MMR Dota 2",
                          description='\n'.join(lines)[:4096], color=GOLD)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.event
async def on_ready():
    print(f'✅ Бот {bot.user} запущен! PostgreSQL: подключение активно')


@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    # только при входе в канал ожидания
    if member.bot or not after.channel or after.channel.id != VOICE_WAITING_ID:
        return
    if before.channel and before.channel.id == VOICE_WAITING_ID:
        return

    for clos_id, clos in load_clos_data().items():
        if not clos.get('locked'):
            continue
        team = get_player_team(clos, str(member.id))
        if not team:
            continue
        target = bot.get_channel(VOICE_RADIANT_ID if team == 'radiant' else VOICE_DIRE_ID)
        if not target:
            continue
        try:
            await member.move_to(target)
        except Exception as e:
            print(f"[AUTO-MOVE] Ошибка: {e}")
        break


def read_token():
    token = os.getenv('DISCORD_TOKEN')
    if not token and os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE, encoding='utf-8-sig') as f:
            token = f.read().strip()
    if not token:
        raise SystemExit(f"Нет токена! Создайте файл {TOKEN_FILE} и вставьте туда токен бота.")
    return token


if __name__ == '__main__':
    bot.run(read_token())
