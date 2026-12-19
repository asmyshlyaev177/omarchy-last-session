-- Puts this folder, which the caller passes, first on the PATH that Hyprland gives to what it starts.
-- Omarchy's defaults put their own folder first, again at each reload, so run this after them.
local shim = ...
local folders = { shim }
for folder in (os.getenv("PATH") or "/usr/local/bin:/usr/bin"):gmatch("[^:]+") do
  if folder ~= shim then
    table.insert(folders, folder)
  end
end
hl.env("PATH", table.concat(folders, ":"))
