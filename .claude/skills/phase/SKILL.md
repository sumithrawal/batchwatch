---
name: phase
description: How every new BatchWatch phase is run, from questions and a short plan to an open PR. Use when the user starts a new phase, says "phase N", or asks for a feature big enough to need its own branch.
---

# Phase

Work through these steps in order. Don't write code before the user says "go".

## 1. Ask
- Read `CLAUDE.md` and the docs for the area being changed.
- Then ask the user up to 5 questions, one at a time, each with options and your recommended default.
- Ask only what changes what you build. Decide or look up everything else yourself. No open questions: ask none.

## 2. Plan
- Write a plan of at most 10 lines, then stop and wait for "go".

## 3. Build
- New branch from an up-to-date `main`. Small commits, one idea each.
- A test for every behaviour. Tests use synthetic data only.
- Never commit real photos, their labels, or regulator data. Check `git status` before each commit.
- Every number, in docs, reports, the PR or chat, carries a data tag (real / planted / synthetic / generated)
  and its n. Never mix tags in one number.

## 4. UI work
- Follow `.claude/skills/frontend-design` and `.claude/skills/landing-page-design`. If either is missing, install it
  first (anthropics/skills `skills/frontend-design`; github.com/2389-research/landing-page-design).
- From landing-page-design take the aesthetic process only (Vibe Discovery, vibe spec, freshness check).
  Skip its marketing copy: conversion, objections, social proof, sales CTAs. Its vibe questions count towards the 5.
- No default template look.
- Check it in a real browser with `.claude/skills/webapp-testing`: screenshots at phone and desktop width.
- When available, also use these plugin skills: `design:ux-copy` for labels and errors, `design:design-critique` on the
  screenshots, `agent-skills:accessibility-engineering` for WCAG 2.2 AA. Skip any that isn't installed and say so.
- Budget: HTMX is the only JavaScript, CSS under 15 KB, whole page under 100 KB. Measure and report both sizes.
- Where a design skill disagrees with this file, this file wins.

## 5. Needs the user's yes, each time
- Merging
- Caddy, cron or systemd changes
- Deleting data
- Paid API calls (give the estimated cost)
- Public ports

A "go" on the plan is not a yes to any of these.

## 6. Before stopping
- CI is green and the PR is open. If CI can't go green, say so and why.
- Update `docs/risk.md` if a hazard, its control or its residual risk changed.

## 7. Paste-back
At most 15 lines: what changed, key numbers (tag and n), decisions you made, what needs the user's yes.
