# cb-cli

Send and receive [Clipboard Bridge](https://github.com/Mattboxx/Clipboard-Bridge) items from a terminal.
Standard library only; no GUI, display or clipboard utility is needed, so it works on headless machines.

```bash
export CB_URL=https://clip.example.com
export CB_TOKEN_FILE=~/.config/clipboard-bridge/token
cb push -t "text"      # also: echo hi | cb push, cb push photo.jpg
cb pull                # newest item
cb ls                  # history
```

See the repository README for every option and the `CB_*` environment variables.
