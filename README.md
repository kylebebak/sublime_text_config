# Sublime Text 4 Configuration

This repo contains the useful (mostly non-generated) files in the `~/Library/Application Support/Sublime Text/Packages/User/` directory. Check [.gitignore](.gitignore) to see which files go in version control.

**Sublime Text** is a highly extensible text editor. Check [Package Control.sublime-settings](Package%20Control.sublime-settings) to see which packages I've installed.

## Setup

```sh
# Symlink this repo into .../Packages/User
rm -dr ~/Library/Application\ Support/Sublime\ Text/Packages/User
ln -s ~/repos/sublime_text_config ~/Library/Application\ Support/Sublime\ Text/Packages/User

# Symlink plugins into their own package, because ST only loads Python files at the top level of a package. Packages load alphabetically, and the name `user_plugins` puts them after TreeSitter, which `tree_sitter_commands.py` imports from
ln -s ~/repos/sublime_text_config/plugins ~/Library/Application\ Support/Sublime\ Text/Packages/user_plugins

# Get a `subl` executable
sudo mkdir /usr/local/bin
sudo ln -s "/Applications/Sublime Text.app/Contents/SharedSupport/bin/subl" ~/.local/bin/subl

# Get `sublime-worktree-project` executable
ln -s ~/repos/sublime_text_config/bin/sublime-worktree-project ~/.local/bin/sublime-worktree-project
```

To install custom packages from git repos, do `cd ~/Library/Application\ Support/Sublime\ Text/Packages`, and `git clone ...` these packages.

## `PATH`

Modify paths in `~/.zprofile`, not in `~/.zshrc`, to make sure Sublime picks them up, e.g. for LSP.
