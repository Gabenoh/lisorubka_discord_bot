import asyncio
import logging
from itertools import islice
from urllib.parse import urlparse

import discord
from discord.ext import commands
from yt_dlp import YoutubeDL

from utils.token import TOKEN

# Налаштування базового логування
logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s - %(levelname)s - %(name)s - %(message)s',
                    filename='/home/galmed/discord_bot/logs/bot.log')
logger = logging.getLogger(__name__)


class MyBot(commands.Bot):
    async def on_ready(self):
        await self.tree.sync()
        logger.info(f"Logged in as {self.user}")


intents = discord.Intents.all()
intents.members = True

bot = MyBot(command_prefix='!', intents=intents)

FFMPEG_OPTIONS = {'before_options': '-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5', 'options': '-vn'}
global global_vol
global_vol = 0.10
queue = asyncio.Queue()
playback_lock = asyncio.Lock()


def _is_http_url(url):
    return isinstance(url, str) and urlparse(url).scheme in ('http', 'https')


def _playlist_entry_url(entry):
    if not isinstance(entry, dict):
        return None

    url = entry.get('webpage_url') or entry.get('url') or entry.get('id')
    if not isinstance(url, str) or not url:
        return None
    if _is_http_url(url):
        return url

    video_id = entry.get('id') or url
    if not isinstance(video_id, str):
        return None
    if 'youtube' in (entry.get('ie_key') or '').lower() or len(video_id) == 11:
        return f'https://www.youtube.com/watch?v={video_id}'
    return url


def extract_track_info(url):
    ydl_opts = {
        'format': 'bestaudio/best',
        'noplaylist': True,
        'quiet': True,
        'no_warnings': True,
    }
    target = url if _is_http_url(url) else f'ytsearch1:{url}'

    with YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(target, download=False)
        if not isinstance(info, dict):
            raise ValueError('Не вдалося отримати інформацію про відео')

        entries = info.get('entries')
        if entries is not None:
            entry = next((item for item in entries if isinstance(item, dict)), None)
            if entry is None:
                raise ValueError('Не знайдено результатів пошуку')
            video_url = _playlist_entry_url(entry)
            if not video_url:
                raise ValueError('Не вдалося визначити URL відео')
            info = ydl.extract_info(video_url, download=False)
            if not isinstance(info, dict):
                raise ValueError('Не вдалося отримати інформацію про відео')

    stream = None
    candidates = [info]
    candidates.extend(info.get('requested_downloads') or [])
    candidates.extend(info.get('formats') or [])
    for candidate in candidates:
        if isinstance(candidate, dict) and candidate.get('url') and candidate.get('acodec') != 'none':
            stream = candidate['url']
            break

    if not stream:
        raise ValueError('Не вдалося отримати URL аудіопотоку')

    channel = info.get('channel') or info.get('uploader')
    title = info.get('title') or 'Unknown'
    if channel:
        title = f'{channel} - {title}'
    return stream, title


def extract_playlist_tracks(playlist_url):
    ydl_opts = {
        'extract_flat': True,
        'playlist_items': '1:25',
        'quiet': True,
        'no_warnings': True,
        'skip_download': True,
    }

    with YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(playlist_url, download=False)

    if not isinstance(info, dict):
        return 'Плейлист', []

    tracks = []
    for entry in islice(info.get('entries') or [], 25):
        entry_url = _playlist_entry_url(entry)
        if entry_url:
            tracks.append((entry_url, entry.get('title') or 'Unknown'))
    return info.get('title') or 'Плейлист', tracks


async def connect_to_voice(ctx):
    voice_state = getattr(ctx.author, 'voice', None)
    voice_channel = getattr(voice_state, 'channel', None)
    if not voice_channel:
        logger.warning(
            f"Користувач {ctx.author.name} спробував підключитись до бота без підключення до голосового каналу на сервері {ctx.guild.name}.")
        await ctx.send("Ви повинні бути підключені до голосового каналу!")
        return

    if ctx.voice_client is None:
        await voice_channel.connect()
        logger.info(f"Бот підключився до голосового каналу '{voice_channel.name}' на сервері '{ctx.guild.name}'.")
    elif ctx.voice_client.channel != voice_channel:
        old_channel = ctx.voice_client.channel
        await ctx.voice_client.move_to(voice_channel)
        logger.info(
            f"Бот переміщено з голосового каналу '{old_channel.name}' до '{voice_channel.name}' на сервері '{ctx.guild.name}'.")
    return ctx.voice_client


async def play_music(ctx, url):
    try:
        voice_client = await connect_to_voice(ctx)
        if not voice_client:
            return
    except Exception as e:
        logger.error(f"Помилка під час підключення до голосового каналу на сервері {ctx.guild.name}: {e}")
        return

    try:
        await queue.put((ctx, url, None))
        logger.info(f"До черги додано посилання на трек ({url}) на сервері '{ctx.guild.name}'.")
        voice_client = ctx.voice_client
        if not voice_client.is_playing() and not voice_client.is_paused():
            await play_next(ctx)
    except Exception as e:
        logger.error(f"Помилка під час відтворення музики за посиланням '{url}' на сервері {ctx.guild.name}: {e}")
        await ctx.send(f"Помилка під час відтворення музики: {e}")


def _schedule_play_next(ctx, error):
    if error:
        logger.error(f"Помилка під час відтворення треку на сервері {ctx.guild.name}: {error}")
    if not bot.loop.is_closed():
        asyncio.run_coroutine_threadsafe(play_next(ctx), bot.loop)


async def play_next(ctx):
    global global_vol
    async with playback_lock:
        voice_client = ctx.voice_client
        if not voice_client or voice_client.is_playing() or voice_client.is_paused():
            return

        while not queue.empty():
            track_ctx, url, _ = await queue.get()
            try:
                stream, title = await asyncio.to_thread(extract_track_info, url)
            except Exception as e:
                logger.warning(f"Не вдалося завантажити трек '{url}', пропускаю: {e}")
                await track_ctx.send(f"Не вдалося завантажити трек, пропускаю його: {e}")
                queue.task_done()
                continue

            voice_client = track_ctx.voice_client
            if not voice_client:
                queue.task_done()
                continue

            try:
                await clear_messages(track_ctx)
                logger.info(f"Початок відтворення треку '{title}' на сервері '{track_ctx.guild.name}'.")
                await track_ctx.send(f'Зараз грає : {title}')
                source = discord.PCMVolumeTransformer(
                    discord.FFmpegPCMAudio(stream, **FFMPEG_OPTIONS), volume=global_vol)
                voice_client.play(source, after=lambda e: _schedule_play_next(track_ctx, e))
            except Exception as e:
                logger.error(f"Не вдалося запустити трек '{title}', пропускаю: {e}")
                await track_ctx.send(f"Не вдалося відтворити трек, пропускаю його: {e}")
                queue.task_done()
                continue

            queue.task_done()
            return

        logger.info(
            f"Черга відтворення закінчилась на сервері {ctx.guild.name}. Бот відключається від голосового каналу.")
        await ctx.send('У черзі закінчились треки')
        await voice_client.disconnect()


@bot.command(name="play", aliases=['p', 'п', 'П', 'P'])
async def play(ctx, *, url):
    await clear_messages(ctx)
    await play_music(ctx, url)


@bot.tree.command(name="play", description="Відтворити музику за URL")
async def slash_play(interaction: discord.Interaction, url: str):
    await interaction.response.send_message(f"Додаю до черги: {url}")
    logger.info(
        f"Користувач {interaction.user.name} запустив відтворення '{url}' через слеш-команду на сервері '{interaction.guild.name}'.")

    ctx = await bot.get_context(interaction)
    await play_music(ctx, url)


@bot.tree.command(name="search", description="Знайти музику в ютуб")
async def slash_search(interaction: discord.Interaction, name: str):
    await interaction.response.send_message(f"Шукаю та додаю до черги: {name}")
    logger.info(
        f"Користувач {interaction.user.name} запустив пошук '{name}' через слеш-команду на сервері '{interaction.guild.name}'.")

    ctx = await bot.get_context(interaction)
    await play_music(ctx, name)


@bot.command(name="next", aliases=['n', 'н', 'наступний'])
async def next_track(ctx):
    if ctx.voice_client and ctx.voice_client.is_playing():
        ctx.voice_client.stop()
        logger.info(f"Користувач {ctx.author.name} пропустив трек на сервері '{ctx.guild.name}'.")
        await clear_messages(ctx, 1)
    else:
        await ctx.send("Зараз нічого не грає.")


@bot.command(name="clearqueue", aliases=['к', 'черга'])
async def clean_queue(ctx):
    global queue
    if not queue.empty():
        queue = asyncio.Queue()
        await ctx.send("Черга очищена.")
        logger.info(f"Чергу очищено користувачем {ctx.author.name} на сервері '{ctx.guild.name}'.")
    else:
        await ctx.send("Черга і так порожня.")


@bot.command(name="clean_queue", description="Очищення черги відтворення")
async def slash_clean_queue(interaction: discord.Interaction):
    ctx = await bot.get_context(interaction)
    global queue
    if not queue.empty():
        queue = asyncio.Queue()
        await ctx.send("Черга очищена.")
        logger.info(f"Чергу очищено користувачем {ctx.author.name} на сервері '{ctx.guild.name}'.")
    else:
        await ctx.send("Черга і так порожня.")


@bot.command(name="stop", aliases=['стоп', 'с', 's'])
async def stop(ctx):
    voice_client = ctx.voice_client
    if voice_client and voice_client.is_playing():
        voice_client.stop()
        await clean_queue(ctx)
        await voice_client.disconnect()
        logger.info(
            f"Відтворення зупинено та бот відключився від голосового каналу на сервері '{ctx.guild.name}' за запитом користувача {ctx.author.name}.")
        await clear_messages(ctx, 1)
    else:
        await ctx.send("Бот не підключений до голосового каналу або нічого не відтворює.")


@bot.command(name='pause', aliases=['пауза'], help='This command pauses the song')
async def pause(ctx):
    voice_client = ctx.voice_client
    if voice_client is not None and voice_client.is_playing():
        voice_client.pause()
        logger.info(f"Відтворення призупинено користувачем {ctx.author.name} на сервері '{ctx.guild.name}'.")
    else:
        await ctx.send("На данний момент нічого не відтворюється")


@bot.command(name='resume', aliases=['старт', 'start'], help='Resumes the song')
async def resume(ctx):
    voice_client = ctx.voice_client
    if voice_client is not None and voice_client.is_paused():
        voice_client.resume()
        logger.info(f"Відтворення відновлено користувачем {ctx.author.name} на сервері '{ctx.guild.name}'.")
    else:
        await ctx.send("Бот нічого не відтворює. використай !play </url_for_music_video> команду")


@bot.command(name="volume", aliases=['vol', 'з'])
async def set_volume(ctx, volume: int = 10):
    global global_vol
    voice_client = ctx.voice_client
    if voice_client:
        if 0 <= volume <= 100:
            volume = volume / 100
            voice_client.source.volume = volume
            global_vol = volume
            await ctx.send(f"Гучність бота була встановлена на {volume * 100}%")
            logger.info(
                f"Гучність бота встановлено на {volume * 100}% користувачем {ctx.author.name} на сервері '{ctx.guild.name}'.")
        else:
            await ctx.send("Будь ласка, вкажіть значення гучності від 0 до 100.")
    else:
        await ctx.send("Бот не підключений до голосового каналу.")


@bot.tree.command(name="volume", description="Встановити гучність відтворення (0-100)")
async def slash_volume(interaction: discord.Interaction, volume: int = 10):
    ctx = await bot.get_context(interaction)

    global global_vol
    voice_client = ctx.voice_client
    if voice_client:
        if 0 <= volume <= 100:
            volume = volume / 100
            voice_client.source.volume = volume
            global_vol = volume
            await interaction.response.send_message(f"Гучність бота встановлена на {volume * 100}%")
            logger.info(
                f"Гучність бота встановлено на {volume * 100}% користувачем {interaction.user.name} на сервері '{interaction.guild.name}'.")
        else:
            await interaction.response.send_message("Будь ласка, вкажіть значення гучності від 0 до 100.")
    else:
        await interaction.response.send_message("Бот не підключений до голосового каналу.")


@bot.tree.command(name="stop", description="Зупинити відтворення та очистити чергу")
async def slash_stop(interaction: discord.Interaction):
    ctx = await bot.get_context(interaction)

    voice_client = ctx.voice_client
    if voice_client and voice_client.is_playing():
        voice_client.stop()
        global queue
        queue = asyncio.Queue()
        await voice_client.disconnect()
        logger.info(
            f"Відтворення зупинено та бот відключився від голосового каналу на сервері '{ctx.guild.name}' за запитом користувача {interaction.user.name}.")
        await interaction.response.send_message("Відтворення зупинено, черга очищена.")
    else:
        await interaction.response.send_message("Бот не підключений до голосового каналу або нічого не відтворює.")


@bot.tree.command(name="next", description="Перейти до наступного треку")
async def slash_next(interaction: discord.Interaction):
    ctx = await bot.get_context(interaction)

    if ctx.voice_client and ctx.voice_client.is_playing():
        ctx.voice_client.stop()
        logger.info(f"Користувач {interaction.user.name} пропустив трек на сервері '{ctx.guild.name}'.")
        await interaction.response.send_message("Перехід до наступного треку...")
    else:
        await interaction.response.send_message("Зараз нічого не грає.")


async def add_playlist_to_queue(ctx, playlist_url):
    voice_client = await connect_to_voice(ctx)
    if not voice_client:
        return

    try:
        title, tracks = await asyncio.to_thread(extract_playlist_tracks, playlist_url)
        if not tracks:
            await ctx.send("Плейлист порожній або не містить дійсних посилань на відео.")
            return

        for url, track_title in tracks:
            queue.put_nowait((ctx, url, track_title))

        logger.info(f"До черги додано {len(tracks)} треків з плейлиста '{title}' на сервері '{ctx.guild.name}'.")
        await ctx.send(f"Плейлист {title}: до черги додано {len(tracks)} треків.")
        if not voice_client.is_playing() and not voice_client.is_paused():
            await play_next(ctx)
    except Exception as e:
        logger.error(f"Помилка при обробці плейлиста '{playlist_url}' на сервері {ctx.guild.name}: {e}")
        await ctx.send(f"Помилка при додаванні плейлисту: {e}")


@bot.command(name="playlist", aliases=['pl', 'пл', 'плейлист'])
async def playlist(ctx, playlist_url):
    await clear_messages(ctx)
    await add_playlist_to_queue(ctx, playlist_url)


@bot.tree.command(name="playlist", description="Додати плейлист до черги")
async def slash_playlist(interaction: discord.Interaction, playlist_url: str):
    await interaction.response.send_message(f"Обробка плейлиста: {playlist_url}")
    ctx = await bot.get_context(interaction)
    await add_playlist_to_queue(ctx, playlist_url)


@bot.command(name="clear", aliases=["clean", "delete", 'видали', 'очисти'])
async def clear_messages(ctx, amount: int = 0):
    try:
        deleted = await ctx.channel.purge(limit=amount + 1)
        if amount > 0:
            logger.info(
                f"Видалено {len(deleted)} повідомлень користувачем {ctx.author.name} в каналі`'{ctx.channel.name}' на сервері '{ctx.guild.name}'.")
    except discord.errors.NotFound:
        logger.warning(f"Спроба видалити повідомлення в неіснуючому каналі на сервері '{ctx.guild.name}'.")
    except discord.errors.Forbidden:
        logger.error(
            f"Бот не має дозволу на видалення повідомлень в каналі '{ctx.channel.name}' на сервері '{ctx.guild.name}'.")


@bot.tree.command(name="clear", description="Видалити певну кількість повідомлень")
async def slash_clear_messages(interaction: discord.Interaction, amount: int = 0):
    await interaction.response.defer(ephemeral=True)

    ctx = await bot.get_context(interaction)

    await clear_messages(ctx, amount)

if __name__ == '__main__':
    bot.run(TOKEN)