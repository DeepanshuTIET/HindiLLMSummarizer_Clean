// Shared light/dark theme for all pages. Load at the end of <body>.
function savedTheme() {
    try { return localStorage.getItem('theme'); } catch (e) { return null; }
}

function applyTheme(theme) {
    const dark = theme === 'dark';
    document.body.classList.toggle('dark', dark);
    document.body.classList.toggle('gradient-bg-dark', dark);
    document.body.classList.toggle('gradient-bg', !dark);
    document.getElementById('sun-icon')?.classList.toggle('hidden', !dark);
    document.getElementById('moon-icon')?.classList.toggle('hidden', dark);
}

function toggleTheme() {
    const theme = document.body.classList.contains('dark') ? 'light' : 'dark';
    try { localStorage.setItem('theme', theme); } catch (e) {}
    applyTheme(theme);
}

applyTheme(savedTheme());
