# Startup file for this interactive Bash window only.
if [[ -f ~/.bashrc ]]; then
    source ~/.bashrc
fi

_cronometer_prefill() {
    local command=${CRONOMETER_LOGIN-} line i
    unset CRONOMETER_LOGIN
    unset -f _cronometer_prefill
    # Startup hooks can append more commands while building the first prompt.
    for i in "${!PROMPT_COMMAND[@]}"; do
        if [[ ${PROMPT_COMMAND[i]} == _cronometer_prefill ]]; then
            unset "PROMPT_COMMAND[$i]"
        fi
    done

    # Use the user's prompt and Readline settings, then stay in this same shell.
    if IFS= read -r -e -i "$command" -p "${PS1@P}" line && [[ -n $line ]]; then
        history -s -- "$line"
        eval -- "$line"
    fi
}

# Run once after Bash loads history and the user's prompt hooks have set PS1.
PROMPT_COMMAND+=(_cronometer_prefill)
