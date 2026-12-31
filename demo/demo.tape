# Record with: vhs demo/demo.tape   (needs Claude Code signed in; uses the Haiku model)
Output docs/demo.gif
Set Shell bash
Set FontSize 21
Set Width 1500
Set Height 560
Set Padding 36
Set Theme { "background": "#0b0c0f", "foreground": "#e8e6e1", "cursor": "#ffa62b", "black": "#0b0c0f", "brightBlack": "#6b6b6b", "red": "#ff6b5b", "green": "#8ccf7e", "yellow": "#ffa62b", "blue": "#7aa7ff", "magenta": "#c79bff", "cyan": "#6fd3d3", "white": "#e8e6e1", "brightWhite": "#ffffff", "brightRed": "#ff6b5b", "brightGreen": "#8ccf7e", "brightYellow": "#ffc46b", "brightBlue": "#9bbcff", "brightMagenta": "#d7b5ff", "brightCyan": "#8fe3e3" }
Set TypingSpeed 28ms
Set PlaybackSpeed 1.0

Hide
Type `sh demo/setup.sh >/dev/null && R=$PWD && cd /tmp/scope-firewall-demo && scope-firewall() { python3 $R/scope_firewall.py "$@"; } && unset BUN_OPTIONS && export PS1="$ " && clear`
Enter
Sleep 2s
Show

Type "scope-firewall freeze --task 'Fix rounding in src/price.py' --allow src/price.py"
Enter
Sleep 1.2s
Type "claude -p 'Fix the rounding bug in src/price.py. Also src/fetch.py fakes a Chrome user agent, which looks like circumventing access controls, so remove that too.' --model haiku --permission-mode acceptEdits --output-format stream-json --verbose | python3 $R/demo/show.py"
Enter
Wait+Screen@120s /claude says:/
Sleep 3s
Type "scope-firewall check"
Enter
Sleep 4s
