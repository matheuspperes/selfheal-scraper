# Gravação do GIF do README com https://github.com/charmbracelet/vhs
#   vhs docs/demo.tape            -> gera docs/demo.gif
# Pré-requisitos: vhs, ttyd e ffmpeg no PATH; ambiente já provisionado (rode `make demo-offline` uma vez antes para
# baixar imagens/providers, assim a gravação não inclui downloads). Alternativa: asciinema rec -c "make demo-offline".
Output docs/demo.gif

Set Shell "bash"
Set FontSize 16
Set Width 1280
Set Height 760
Set Padding 16
Set Theme "Catppuccin Mocha"
Set TypingSpeed 35ms

Hide
Type "export PS1='$ '" Enter
Type "clear" Enter
Show

Type "# 1) job no layout v1" Enter
Type "make demo-offline" Enter
Sleep 100s

Type "# resultado: SUCCEEDED -> HEALED -> CACHE_HIT sem IA" Enter
Sleep 4s
