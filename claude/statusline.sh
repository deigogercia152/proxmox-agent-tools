#!/bin/bash
# Status line de Claude Code: Clawd + modelo, git, subagentes, límites de uso y caché.

export LC_NUMERIC=C LC_CTYPE=en_US.UTF-8   # UTF-8 para medir bien "sesión", "caché", █…
input=$(cat)
j() { jq -r "$1 // empty" <<<"$input"; }
# GNU (Linux) first, BSD (macOS) as fallback.
mtime() { stat -c %Y "$1" 2>/dev/null || stat -f %m "$1" 2>/dev/null; }
fmt_epoch() { date -d "@$1" "$2" 2>/dev/null || date -r "$1" "$2"; }

ORANGE=$'\e[38;2;217;119;87m'; DIM=$'\e[2m'; CYAN=$'\e[36m'; GREEN=$'\e[32m'
YELLOW=$'\e[33m'; RED=$'\e[31m'; RESET=$'\e[0m'
SEP="${DIM} · ${RESET}"

pct_color() { # verde <50, amarillo <80, rojo resto
  local p=${1%.*}
  if (( p < 50 )); then printf '%s' "$GREEN"; elif (( p < 80 )); then printf '%s' "$YELLOW"; else printf '%s' "$RED"; fi
}

bar() { # $1 porcentaje lleno, $2 color; 8 celdas
  local p=${1%.*} w=8 i out=""
  (( p < 0 )) && p=0; (( p > 100 )) && p=100
  local n=$(( (p * w + 50) / 100 ))
  for (( i = 0; i < w; i++ )); do (( i < n )) && out+="█" || out+="░"; done
  printf '%s%s%s%s%s' "$2" "${out:0:n}" "$DIM" "${out:n}" "$RESET"
}

tokens() { # 54822 -> 55k
  local n=$1
  if (( n >= 1000000 )); then printf '%d.%dM' $(( n / 1000000 )) $(( n % 1000000 / 100000 ))
  elif (( n >= 1000 )); then printf '%dk' $(( (n + 500) / 1000 )); else printf '%d' "$n"; fi
}

vlen() { # ancho visible (sin códigos de color)
  local s; s=$(sed $'s/\e\\[[0-9;]*m//g' <<<"$1"); printf '%d' "${#s}"
}

pad() { # $1 texto (puede llevar color), $2 ancho visible mínimo
  local n=$(( $2 - $(vlen "$1") ))
  (( n < 0 )) && n=0
  printf '%s%*s' "$1" "$n" ''
}

# Anchos fijos para que barras y columnas queden alineadas
LBL1=6   # "sesión" / "caché"
LBL2=8   # "semana" / "contexto"
VAL=4    # "16%" / "60m" / "100%"

# --- Línea 1: modelo, carpeta, git y subagentes ---
model=$(j '.model.display_name')
dir=$(j '.workspace.current_dir'); dir=${dir:-$(j '.cwd')}
line1="${ORANGE}${model:-?}${RESET}${SEP}${CYAN}${dir##*/}${RESET}"

if git -C "$dir" rev-parse --is-inside-work-tree &>/dev/null; then
  branch=$(git -C "$dir" branch --show-current 2>/dev/null)
  [[ -z $branch ]] && branch=$(git -C "$dir" rev-parse --short HEAD 2>/dev/null)
  dirty=""; [[ -n $(git -C "$dir" status --porcelain 2>/dev/null | head -1) ]] && dirty="${YELLOW}*${RESET}"
  line1+="${SEP}${GREEN}⎇ ${branch}${RESET}${dirty}"
else
  line1+="${SEP}${DIM}sin git${RESET}"
fi

# Subagentes en marcha: <sesión>/subagents/agent-*.meta.json sin "finished": true.
# Se ignoran los que llevan 30 min sin escribir (sesión cerrada a medias).
transcript=$(j '.transcript_path')
subdir="${transcript%.jsonl}/subagents"
if [[ -n $transcript && -d $subdir ]]; then
  now=$(date +%s); n=0; names=""
  for meta in "$subdir"/*.meta.json; do
    [[ -e $meta ]] || continue
    jq -e '.finished == true' "$meta" >/dev/null 2>&1 && continue
    log="${meta%.meta.json}.jsonl"
    mt=$(mtime "$log" || mtime "$meta")
    (( now - mt > 1800 )) && continue
    n=$(( n + 1 ))
    names+="${names:+, }$(jq -r '.description // .agentType // "?"' "$meta")"
  done
  if (( n > 0 )); then
    (( ${#names} > 40 )) && names="${names:0:39}…"
    (( n == 1 )) && word="subagente" || word="subagentes"
    line1+="${SEP}${YELLOW}⚙ ${n} ${word}${RESET} ${DIM}${names}${RESET}"
  fi
fi

# --- Línea 2: uso de la sesión (5h) y de la semana (7d) ---
limit() { # $1 etiqueta, $2 clave, $3 ancho de etiqueta
  local p r
  p=$(j ".rate_limits.$2.used_percentage")
  [[ -z $p ]] && { printf '%s%s%s' "$(pad "$1" "$3")" " ${DIM}—" "$RESET"; return; }
  p=$(printf '%.0f' "$p")
  r=$(j ".rate_limits.$2.resets_at")
  local reset=""
  if [[ -n $r ]]; then
    [[ $r =~ ^[0-9]+$ ]] || r=$(jq -rn --arg d "$r" '$d | sub("\\.[0-9]+";"") | fromdateiso8601')
    if [[ $2 == five_hour ]]; then reset=$(fmt_epoch "$r" +%H:%M); else reset=$(fmt_epoch "$r" '+%a %H:%M'); fi
    reset=" ${DIM}(reset ${reset})${RESET}"
  fi
  local c; c=$(pct_color "$p")
  printf '%s %s %s%s' "$(pad "$1" "$3")" "$(bar "$p" "$c")" "$(pad "${c}${p}%${RESET}" $VAL)" "$reset"
}
cell2a=$(limit sesión five_hour $LBL1)
cell2b=$(limit semana seven_day $LBL2)

# --- Línea 3: caché y contexto ---
cell3a="$(pad caché $LBL1) ${DIM}—${RESET}"
if [[ -f $transcript ]]; then
  last=$(grep '"type":"assistant"' "$transcript" | tail -1)
  if [[ -n $last ]]; then
    read -r ts ttl last_ctx < <(jq -r '.message.usage as $u | [(.timestamp | sub("\\.[0-9]+";"") | fromdateiso8601),
      (if ($u.cache_creation.ephemeral_1h_input_tokens // 0) > 0 then 3600 else 300 end),
      (($u.input_tokens // 0) + ($u.cache_creation_input_tokens // 0) + ($u.cache_read_input_tokens // 0))] | @tsv' <<<"$last")
    left=$(( ts + ttl - $(date +%s) ))
    if (( left > 0 )); then
      cpct=$(( left * 100 / ttl ))
      if (( cpct > 50 )); then cc=$GREEN; elif (( cpct > 20 )); then cc=$YELLOW; else cc=$RED; fi
      cell3a="$(pad caché $LBL1) $(bar "$cpct" "$cc") $(pad "${cc}$(( (left + 59) / 60 ))m${RESET}" $VAL) ${DIM}(hasta $(fmt_epoch $((ts + ttl)) +%H:%M))${RESET}"
    else
      cell3a="$(pad caché $LBL1) ${RED}expirada${RESET}"
    fi
  fi
fi
# Contexto: barra = porcentaje, número = tokens usados
ctx_tok=$(jq -r '.context_window.current_usage // empty | (.input_tokens // 0) + (.cache_creation_input_tokens // 0) + (.cache_read_input_tokens // 0)' <<<"$input")
ctx_tok=${ctx_tok:-$last_ctx}
ctx_size=$(j '.context_window.context_window_size'); ctx_size=${ctx_size:-200000}
ctx=$(j '.context_window.used_percentage')
[[ -z $ctx && -n $ctx_tok ]] && ctx=$(( ctx_tok * 100 / ctx_size ))
cell3b=""
if [[ -n $ctx ]]; then
  ctx=$(printf '%.0f' "$ctx")
  cell3b="$(pad contexto $LBL2) $(bar "$ctx" "$(pct_color "$ctx")")"
  [[ -n $ctx_tok ]] && cell3b+=" $(tokens "$ctx_tok")${DIM}/$(tokens "$ctx_size")${RESET}"
fi

# Columna izquierda al mismo ancho en ambas líneas → la derecha queda alineada
w2=$(vlen "$cell2a"); w3=$(vlen "$cell3a"); (( w3 > w2 )) && w2=$w3
line2="$(pad "$cell2a" "$w2")${SEP}${cell2b}"
line3="$(pad "$cell3a" "$w2")"; [[ -n $cell3b ]] && line3+="${SEP}${cell3b}"

# --- Clawd animado (la status line se redibuja cada segundo) ---
# Los ojos son los huecos de ▛ y ▜; moverlos a la vez da la mirada.
now=$(date +%s); t=$(( now % 60 ))
head=" ▐▛███▜▌ "; body="▝▜█████▛▘"; feet="  ▘▘ ▝▝  "

mtime=$(mtime "$transcript" || echo 0)
if [[ $cell3a == *expirada* ]]; then        # caché caducada: Clawd se duerme
  (( now % 2 )) && head=" ▐▀███▀▌z" || head=" ▐▀███▀▌Z"
elif (( now - mtime < 5 )); then            # trabajando: camina y mira al frente
  (( now % 2 )) && feet="   ▘ ▝▝  " || feet="  ▘▘ ▝   "
  (( now % 7 == 0 )) && head=" ▐█████▌ "
elif (( t >= 30 && t < 34 )); then          # saluda con el brazo
  (( now % 2 )) && head="▗▐▛███▜▌ " || head="▖▐▛███▜▌ "
  body=" ▜█████▛▘"
elif (( t >= 12 && t < 14 )); then          # mira a la izquierda
  head=" ▐▜███▜▌ "
elif (( t >= 14 && t < 16 )); then          # mira a la derecha
  head=" ▐▛███▛▌ "
elif (( t == 45 )); then                    # saltito: encoge las patas
  feet="         "
elif (( now % 6 == 0 )); then               # parpadeo
  head=" ▐█████▌ "
fi
printf '%s %s\n' "${ORANGE}${head}${RESET}" "$line1"
printf '%s %s\n' "${ORANGE}${body}${RESET}" "$line2"
printf '%s %s\n' "${ORANGE}${feet}${RESET}" "$line3"
