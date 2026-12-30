# Use cases/Scenarios for permissions:
The idea of a permissions system is to get in the way as little as possible while preventing
anything that the user or their IT governance would declare strongly unwanted or a catastrophic
event. We do want an easy to understand notion of what the agent can do that the user specifies
and want to avoid the user having to click through too many, too hard to understand or non-actionable
permission questions.

## Closed World in Docker
A user has an existing devcontainer setup that provides all the services needed for developing
and testing the project, including an app container that includes the runtime and development
dependencies for the app.
Assuming the app itself only connects to a finite number of allowlisted hosts, we can close off
the networking entirely.

## Local development
The use case for Seatbelt or bwrap is the use of the local development environment which has been
carefully set up by the user. We want to provide all the value that the user can derived from
homebrew-installed or system software, or custom installed software in common locations, while
raising/escalating with unavailable programs, software or libraries rather than letting the
agent probe places that typically offer more problems than solutions (e.g. - don't use the JVM
from an installed mac application, don't use another user's unsecured SSH keys)

In the case of package caches shared across workspaces (e.g. uv or cargo) we only want the respective
tool to make changes to these package caches (or, for an additional layer of security, maintain
a per-workspace cache rather than a global one)

## Networked development
We use lots of different services in developing and debugging our applications and in running
experiments, and in the default case the agent will run with the credentials of the user which
may have a broader scope than what we want the agent to reach. For example, a user may have github
access to projects from a different organization, or different projects from that user, or they
may have admin access to a Kubernetes cluster where the agent is only supposed to investigate logs.

In some cases (e.g. AWS and a derived/narrower IAM role) we can use a sandboxing approach; in many
other cases we'll need an analysis ahead of time (static analysis) to determine what a given command
would do.

In the case of network resources, we want a description of the scope that an agent can work with,
and want to avoid (a) tearing down things that are needed, (b) opening resources to the public
(e.g. publishing information to a public github repository), (c) changing information that shouldn't
be touched manually or directly by the agent.

What I want
 - Have a clear documented notion for the allowed scope of agent actions which is automatically enforced
 - Stop any fishy workaround (i.e. obfuscation of access to network resources), if possible using well-developed
   static analysis

Things that I don't want
 - relying mainly on an implicit idea of the allowed agent, and asking for things that go beyond
 - anything that encourages or forces the user to run with "permissions off"