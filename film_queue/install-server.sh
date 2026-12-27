#!/usr/bin/env bash
# Install the optional queue from a trusted checkout, after scripts/install.sh.
set -Eeuo pipefail
umask 077
export LC_ALL=C.UTF-8
export PYTHONUTF8=1
export DEBIAN_FRONTEND=noninteractive
root=/opt/film_queue
bot=/opt/instaload
plugin=$bot/filmqueue
drop=/etc/systemd/system/instaload.service.d
override=$drop/80-filmqueue.conf
unit=film-queue.service
service=/etc/systemd/system/$unit
src=$(cd "$(dirname "$0")" && pwd -P)
seed_dir=
die() { printf 'Ошибка. %s\n' "$*" >&2; exit 1; }
[[ $(id -u) == 0 ]] || die 'Запустите установку от root'
[[ -d /run/systemd/system ]] || die 'Для этой установки нужен systemd'
[[ -t 0 ]] || die 'Нужен интерактивный терминал SSH для выбора чата и расписания'
if (( $# )); then
    [[ $# == 2 && $1 == --seed-dir && -d $2 && ! -L $2 ]] || die 'Допускается только --seed-dir КАТАЛОГ'
    [[ ! -e "$root" ]] || die 'Начальные списки задаются только при первой установке'
    seed_dir=$(cd "$2" && pwd -P)
fi
[[ "$src" != "$root" && "$src" != "$root/"* ]] || die 'Запустите установщик из отдельного клона репозитория'
exec 9>/run/lock/filmqueue-deploy.lock
flock -n 9 || die 'Установка уже идёт'
[[ ! -L "$root" && ! -L "$service" ]] || die 'Обнаружена символическая ссылка на каталог приложения или unit'
if [[ -e "$root" ]]; then
    [[ -d "$root" && -f "$root/queue_bot.py" && -f "$root/engine/core.py" ]] || die "В $root другие файлы. Ничего не изменено"
    for item in .env data channels.txt priority.txt history.txt; do
        [[ ! -L "$root/$item" ]] || die "В прежней установке $item является ссылкой"
    done
    if [[ -d "$root/data" && -n $(find "$root/data" -type l -print -quit) ]]; then
        die 'В каталоге data есть символические ссылки. Приведите пути в порядок перед обновлением'
    fi
fi
if [[ -n "$seed_dir" ]]; then
    for name in channels.txt priority.txt history.txt; do
        f="$seed_dir/$name"
        [[ ! -L "$f" && ( ! -e "$f" || -f "$f" ) ]] || die "Некорректный файл $name"
    done
fi
current=$(systemctl show -p FragmentPath --value "$unit" 2>/dev/null || true)
[[ -z "$current" || "$current" == "$service" ]] || die 'Обнаружен другой системный unit с этим именем'
if [[ -e "$service" ]]; then
    grep -Fq '/opt/film_queue/queue_bot.py run' "$service" || die 'Чужой сервис с таким именем'
fi
echo '[1/5] Проверка Instaload и места на сервере'
echo 'Экономный режим. При исходнике до 160 МБ подготовка требует 320 МБ, хранится один готовый MP4.'
[[ -x "$bot/venv/bin/python" && -f "$bot/app/instaload/film.py" && -f "$bot/app/instaload/film_ai.py" && -f "$bot/app/instaload/film_queue.py" ]] || die 'Сначала установите версию бота из этого клона через scripts/install.sh'
for mod in bot config film_queue; do
    cmp -s "$src/../instaload/$mod.py" "$bot/app/instaload/$mod.py" || die "Версии $mod.py отличаются. Обновите бота через scripts/install.sh"
done
systemctl is-active --quiet instaload.service || die 'Сначала проверьте работу instaload.service'
[[ $(systemctl show -p User --value instaload.service) == instaload ]] || die 'Ожидался пользователь instaload'
[[ $(systemctl show -p WorkingDirectory --value instaload.service) == "$bot/app" ]] || die 'Проверьте WorkingDirectory службы instaload'
[[ ! -L "$drop" && ! -L "$override" && ! -L "$plugin" ]] || die 'Символическая ссылка в пути расширения'
if [[ -f "$override" ]]; then
    grep -Fxq '# FilmQueue managed extension v1' "$override" || die 'Уже есть сторонняя настройка 80-filmqueue.conf'
fi
if [[ -e "$plugin" ]]; then
    [[ -d "$plugin" && -f "$plugin/.managed-v1" && ! -L "$plugin/.managed-v1" && ! -L "$plugin/target.json" && ! -L "$plugin/bridge.py" ]] || die 'Занят каталог расширения Instaload'
fi
runuser -u instaload -- "$bot/venv/bin/python" -I -B -c 'import sys; assert sys.version_info >= (3,11); sys.path.insert(0,"/opt/instaload/app"); from instaload import bot, film, film_queue; assert hasattr(film.Profiles, "reserve") and callable(film_queue.open_gateway)' || die 'Проверьте версию Instaload и окружение Python'
echo 'При подключении будет один перезапуск instaload.service. Конфигурация бота и хранилище ключей сохраняются.'
mkdir -p /opt
echo "Свободное место на разделе приложения и в системном каталоге временных файлов"
df -hP /opt /tmp
pkgs=()
for pkg in python3 python3-venv ffmpeg nodejs ca-certificates; do
    if ! dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null | grep -q '^install ok installed$'; then
        pkgs+=("$pkg")
    fi
done
if (( ${#pkgs[@]} )); then
    apt-get update
    apt-get install -y --no-install-recommends "${pkgs[@]}"
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info>=(3,11) else 1)' || die 'Нужен Python 3.11+'
if ! id filmqueue >/dev/null 2>&1; then
    useradd --system --user-group --home-dir "$root" --shell /usr/sbin/nologin filmqueue
fi
[[ $(id -u filmqueue) != 0 && $(id -gn filmqueue) == filmqueue ]] || die 'Проверьте системного пользователя filmqueue'
free=$(df -Pk /opt | awk 'END {print $4}')
# Allow for the deployment itself and the copy of the old queue.
# The separate post-install check measures actual available bytes as filmqueue.
# Default compact threshold 320 MB and room for the fresh venv.
need=375000
if [[ -d "$root/data" ]]; then
    need=$((need+$(du -sk "$root/data" | cut -f1)))
fi
((free >= need)) || die "На /opt свободно $free КиБ. Для установки с рабочим запасом и копией очереди нужно $need КиБ. Проверьте df -h /opt и размер /opt/film_queue/data"
backup=$(mktemp -d /opt/.filmqueue-backup.XXXXXXXX)
had=0
was_active=0
was_enabled=0
installed=0
finished=0
plugin_changed=0
bot_restarted=0
if [[ -d "$plugin" ]]; then cp -a "$plugin" "$backup/bot-plugin"; fi
if [[ -f "$override" ]]; then cp -a "$override" "$backup/bot-dropin"; fi
if [[ -f "$service" ]]; then cp -a "$service" "$backup/unit"; fi
systemctl is-active --quiet "$unit" && was_active=1
systemctl is-enabled --quiet "$unit" 2>/dev/null && was_enabled=1
restore() {
    local rc=$?
    trap - EXIT INT TERM HUP
    if (( finished )); then exit "$rc"; fi
    set +e
    echo 'Установка не завершена. Восстанавливаю предыдущую версию.' >&2
    if (( installed )); then
        systemctl stop "$unit" 2>/dev/null
        if (( !was_enabled )); then systemctl disable "$unit" 2>/dev/null; fi
        if [[ -d "$root" ]]; then
            mv -T "$root" "$backup/failed"
            # Discard only the disposable venv made in THIS failed transaction.
            if [[ -f "$backup/failed/.installing" && -f "$backup/failed/.venv/pyvenv.cfg" && ! -L "$backup/failed/.venv" ]]; then
                rm -rf --one-file-system -- "$backup/failed/.venv"
            fi
        fi
        if [[ -f "$backup/unit" ]]; then cp -a "$backup/unit" "$service"; else rm -f -- "$service"; fi
    fi
    if ((had)) && [[ -d "$backup/app" && ! -e "$root" ]]; then mv -T "$backup/app" "$root"; fi
    if ((plugin_changed)); then
        if [[ -d "$plugin" ]]; then mv -T "$plugin" "$backup/failed-plugin"; fi
        if [[ -d "$backup/bot-plugin" ]]; then cp -a "$backup/bot-plugin" "$plugin"; fi
        if [[ -f "$backup/bot-dropin" ]]; then cp -a "$backup/bot-dropin" "$override"; else rm -f -- "$override"; fi
    fi
    systemctl daemon-reload
    if ((bot_restarted)); then
        systemctl reset-failed instaload.service 2>/dev/null || true
        systemctl restart instaload.service || echo 'Проверьте состояние instaload.service' >&2
    fi
    if ((was_enabled)); then systemctl enable "$unit"; fi
    if ((was_active)); then systemctl start "$unit"; fi
    echo "Каталог восстановления $backup" >&2
    if (( rc==0 )); then rc=1; fi
    exit "$rc"
}
trap restore EXIT
trap 'exit 130' INT TERM HUP
echo '[2/5] Сохранение предыдущей установки и перенос базы'
if ((was_active)) || [[ -f "$service" ]]; then systemctl stop "$unit"; fi
if [[ -d "$root" ]]; then
    for name in run prepare publish scan export channels; do
        f="$root/data/$name.lock"
        if [[ -f "$f" ]]; then flock -n "$f" true || die "Ещё работает ручной процесс $name"; fi
    done
    had=1
    mv -T "$root" "$backup/app"
    echo "Резервная копия $backup/app"
fi
installed=1
install -d -m 0750 -o root -g filmqueue "$root"
# Only code files belong to a deployment. Never copy a checkout's database,
# cookies, .env, virtualenv, private sources or Python cache.
for dir in engine tests; do
    install -d -o root -g filmqueue -m 0750 "$root/$dir"
done
for name in .env.example configure.py queue_bot.py requirements.txt \
    engine/{__init__,bounded_ytdlp,client,core,feeds,post,recognize,vision,work}.py \
    tests/test_{bot,compact,configure,priority,storage}.py; do
    [[ -f "$src/$name" && ! -L "$src/$name" ]] || die "Проверьте файл $name в репозитории"
    install -o root -g filmqueue -m 0640 "$src/$name" "$root/$name"
done
cd "$root"
touch .installing
if [[ -d "$backup/app/data" ]]; then cp -a "$backup/app/data" "$root/data"; fi
install -d -o filmqueue -g filmqueue -m 0700 "$root/data" "$root/.venv"
chown -hR filmqueue:filmqueue "$root/data"
install -d -o filmqueue -g filmqueue -m 0700 "$root/data/.install-tmp"
if [[ -f "$backup/app/.env" ]]; then
    install -o filmqueue -g filmqueue -m 0600 "$backup/app/.env" .env
else
    install -o filmqueue -g filmqueue -m 0600 .env.example .env
fi
if ((had)); then seed_dir="$backup/app"; fi
for name in channels.txt history.txt priority.txt; do
    if [[ -n "$seed_dir" && -f "$seed_dir/$name" ]]; then
        install -o filmqueue -g filmqueue -m 0600 "$seed_dir/$name" "$name"
    fi
done
if [[ ! -e channels.txt ]]; then
    install -m 0600 -o filmqueue -g filmqueue /dev/null channels.txt
    echo 'Каналы можно добавить после установки командой scripts/filmqueue.sh add'
fi
as_app() {
    runuser -u filmqueue -- env HOME="$root" PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 XDG_CACHE_HOME="$root/data/.install-tmp/cache" TMPDIR="$root/data/.install-tmp" PYTHONDONTWRITEBYTECODE=1 PYTHONUTF8=1 "$@"
}
echo '[3/5] Установка Python-зависимостей и проверка очереди'
as_app python3 -m venv .venv
as_app .venv/bin/python -m pip install --no-compile --no-cache-dir --disable-pip-version-check -q -r requirements.txt
as_app .venv/bin/python -m pip check
as_app .venv/bin/python -c 'from pathlib import Path; import tempfile; tmp=Path(tempfile.gettempdir()).resolve(); print("Временная папка установки", tmp); assert tmp == Path("data/.install-tmp").resolve(), "Проверьте права пользователя filmqueue на каталог data"'
# Always apply compact settings to the NEW copy, including upgrades from old .env.
as_app .venv/bin/python - <<'PYCOMPACT'
from pathlib import Path
import re
p=Path(".env")
lines=p.read_text(encoding="utf-8-sig").splitlines()
lines=[s for s in lines if not re.match(r"^\s*(?:export\s+)?(?:STORAGE_MODE|READY_BUFFER|PREP_BATCH)\s*=",s)]
p.write_text("\n".join(lines+["STORAGE_MODE=compact","READY_BUFFER=1","PREP_BATCH=1",""]),encoding="utf8")
PYCOMPACT
as_app .venv/bin/python queue_bot.py check-disk
as_app .venv/bin/python -m unittest discover -s tests -q >/dev/null
echo '[4/5] Подключение существующего бота и выбор профиля /film'
plugin_changed=1
install -d -m 0755 -o root -g root "$plugin" "$drop"
[[ ! -L "$plugin/.managed-v1" ]] || die 'Проверьте метку расширения'
install -m 0644 /dev/null "$plugin/.managed-v1"
# A v1.2.2 ExecStart override is superseded by the bot's native hook.
# Its old entry point and binding are already saved in the rollback directory.
rm -f -- "$plugin/bridge.py"
rm -f -- "$plugin/target.json"
install -m 0644 "$src/systemd/80-filmqueue.conf" "$override"
systemctl daemon-reload
bot_restarted=1
systemctl restart instaload.service
as_app .venv/bin/python configure.py > "$backup/target.new"
install -m 0640 -o root -g instaload "$backup/target.new" "$plugin/target.json"
rm -f -- "$backup/target.new"
as_app .venv/bin/python queue_bot.py check-chat
systemctl is-active --quiet instaload.service || die 'Сервис Instaload не работает'
as_app .venv/bin/python queue_bot.py check-disk
as_app .venv/bin/python queue_bot.py doctor
as_app .venv/bin/python queue_bot.py export
as_app .venv/bin/python -c 'import sqlite3,sys;db=sqlite3.connect("data/queue.db");sys.exit(0 if db.execute("PRAGMA quick_check").fetchone()[0]=="ok" else 1)'
echo '[5/5] Запуск и проверка systemd'
install -m 0644 "$src/systemd/$unit" "$service"
systemctl daemon-reload
systemctl enable --now "$unit"
sleep 3
systemctl is-active --quiet "$unit" || die 'Сервис не запустился'
[[ $(systemctl show -p MainPID --value "$unit") -gt 0 ]] || die 'Нет работающего процесса'
rm -f -- "$root/.installing"
finished=1
if ! rmdir "$backup" 2>/dev/null; then echo "Каталог восстановления $backup"; fi
echo 'FILMQUEUE_OK · очередь подключена к Instaload'
systemctl show -p MainPID -p ActiveState -p SubState -p UnitFileState "$unit"
echo 'Журнал доступен через journalctl -u film-queue -n 40 --no-pager'
