# TechPulse design summary

This document describes the current presentation layer for the Flask app in
`PythonProject/`. Design changes must preserve routes, forms, links, permissions,
data, and JavaScript behavior.

## Shared visual system

- Font: Inter with UI system, Segoe UI, and Arial fallbacks.
- Canvas: soft light blue-gray (`#f3f6fa`); cards and panels are white.
- Main text: `#243447`; secondary text: `#667085`.
- Accent: teal blue `#176b87`; primary button navy `#0b1f3a`.
- Lines: `#e4e9f0`; semantic success, warning, and danger colors use muted green,
  amber, and red.
- Shared surfaces use compact radii and subtle shadows. Controls and buttons
  share a consistent 42px minimum height and visible keyboard focus.

Login and registration retain their dark animated backdrop with light form
panels. The public landing page uses its light palette. QR images keep a solid
white background and remain free of filters and shadows.

## Stylesheet layers

Each full page loads its page-specific stylesheet first, followed by
`assets/professional.css`, then `assets/system-wide-redesign.css`. The final
shared fixes are at the end of `system-wide-redesign.css`. Page-specific files
are linked only from the pages that use them; the shared theme include provides
the two shared layers and common fonts/icons.

`professional.css` provides shared tokens and components. The system-wide sheet
sets the final common layer and holds compatibility styling for current and
newer pages. Existing page CSS keeps specialized layouts and feature styling.

## Layout and navigation

- Signed-in pages use a fixed dark sidebar (248px, 214px at widths up to 1360px)
  and a white header. Below 1024px, navigation becomes a horizontally scrollable
  top bar.
- Main content stays centered with responsive padding. Cards and grids collapse
  for narrower screens; wide tables scroll inside their own wrappers.
- Page and main-container scrollbars are visually hidden without disabling
  scrolling. Table wrappers retain horizontal scrolling.

## Page styles

Page-specific layout remains in its own stylesheet, including the dashboard,
equipment and borrowing workspaces, PC Lab, analytics, reports, logs, profile,
settings, QR pages, authentication, and system pages. Newer feature selectors
must be retained when merging older design blocks.

Status badges keep readable text labels and use semantic colors: green for
available/online, amber for pending, red for errors/overdue, and gray for
offline or neutral states.
