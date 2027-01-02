---
title: "Naming agents"
description: "How {{product}} names agents, and how org, fleet, project and role fit together."
---

Every agent has one name. You use it for everything: `cct send <name>`, `cct peek <name>`, `cct <name>` to attach or resume. A good name tells you at a glance whose it is and what it does.

## The four labels

| Label | What it is | Example |
|---|---|---|
| **org** | a group of fleets, usually one area of your work | `work`, `personal` |
| **fleet** | a group of agents that work together; one manager keeps its report | `web` |
| **project** | the repo or folder the agent works in | `myapp` |
| **role** | what the agent does; it picks the documents the agent reads first | `master`, `dev`, `research` |

Only the **name** is the agent's identity. Org, fleet and role are labels on it. You can change them without renaming (`cct set-fleet`, `cct role`), and rename without losing the conversation (`cct rename <old> <new>`).

## The pattern

`<project>-<role>`, in lowercase:

```
myapp-master     the manager of the myapp fleet
myapp-dev        a developer on myapp
myapp-research   a researcher on myapp
myapp-reviewer   a reviewer
```

`cct up myapp master dev research reviewer` makes exactly these names, in a fleet called `myapp`. When one fleet covers several projects, use the fleet as the first word: `<fleet>-<role>`, for example `web-master` and `web-dev`.

Agents for a short job get the job in the name, and a number if there are several: `<fleet>-<task>-<n>`, for example `web-login-1`, `web-login-2`. Give such an agent a lifetime with `--ttl 2h`, and it is stopped and archived when the time is up.

A few conventions that work well:
- One manager per fleet, named `<fleet>-master` or `<fleet>-manager`.
- The last word is the role. {{product}} reads it: a name ending in `-master`, `-manager`, `-lead` or `-architect` gets the manager documents, `-research` or `-scout` the research documents, anything else the developer documents. So `web-research` is a researcher, `web-researcher` is a developer. See [Roles and formations](/agent-roles).
- Short beats clever: two or three words. Most agent names are `<project>-<role>`.

## The rules

- Lowercase letters and digits, with single hyphens inside: `[a-z0-9]` and `-`.
- At most 64 characters.
- No trailing or double hyphen; no `:` or `@` (they address other hosts: `host:name`).
- Whatever you type is lowercased, and spaces become hyphens, before the rules apply.

A name that breaks a rule is refused with the reason, and nothing is started.

## Org, fleet and folder

A fleet belongs to one org (`cct org add <org>`, then `cct org add-fleet <org> <fleet>`). By convention, an agent's folder is `~/Agent/<org>/<project>`, so the org is visible from the path too. `cct ls` can filter by `--org` and `--fleet`.

See also: [Roles and formations](/agent-roles), [Fleets and tags](/fleets-tags), [`cct rename`](/reference/organize).
