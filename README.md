# maubot-calendar

An agentic calendar assistant for Matrix, built as a maubot plugin.

## Goal

Talk to an agent in a Matrix room that connects to your CalDAV server and helps
you add things to your calendar (and eventually query and manage it).

## Initial direction (not yet decided)

- maubot plugin, like the other bots in `../`
- Pluggable LLM backends, in the style of `../maubot-chatgpt` (which currently
  talks to DigitalOcean inference endpoints, among others)
- CalDAV as the calendar backend
