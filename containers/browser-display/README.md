# browser-display

A screen for a pod, viewed and used from your own web browser. It's for an
app that needs a person at a browser window inside the cluster, such as an MCP
server's sign-in (`task mcp:login -- --browser`, `kubernetes/apps/mcp/README.md`).

It runs as a sidecar. The app container in the same pod sets the same
`DISPLAY`, and the windows it opens appear on this screen. You reach the
screen with `kubectl port-forward` and open it in a browser tab, where your
mouse and keyboard drive it.

- **Display:** TigerVNC's `Xvnc` (an X server and VNC server in one).
- **Viewer:** noVNC, served by `websockify`, which also bridges the page to
  `Xvnc`.

All of it comes from Debian packages, so a rebuild picks up their updates and
no version in the Dockerfile needs tracking.

## Contract

| Setting | Default | Meaning |
| --- | --- | --- |
| `DISPLAY` | `:99` | The X display to create. Set the same value on the app container. |
| `GEOMETRY` | `1300x860` | Screen size. The default fits a Chromium window at its usual size. |
| `WEB_PORT` | `6080` | The viewer's port, on 127.0.0.1. |
| `VNC_PORT` | `5900` | The VNC port, on 127.0.0.1, for the viewer only. |

- **Sockets:** the X socket is `/tmp/.X11-unix/X<n>`, plus Linux's abstract
  socket of the same name. Containers in one pod share the abstract socket
  through the pod's network. Mounting one `emptyDir` at `/tmp/.X11-unix` in
  both containers also shares the file.
- **Writable paths:** `/tmp` must be writable; mount an `emptyDir` there under
  a read-only root filesystem.
- **User:** runs as 1000:1000 and works as any user. Needs no capabilities.
- **Lifecycle:** stops on SIGTERM within a second, with exit code 0. If
  `Xvnc` or `websockify` stops by itself, the container exits with its code.

## Access

- **Where it listens:** both ports listen only on 127.0.0.1, and the screen has
  no password. Nothing outside the pod can reach them except
  `kubectl port-forward`.
- **Who can use it:** anyone with port-forward rights on the pod. Those are the
  same people who can already `kubectl exec` into it.
- **How long it's exposed:** keep the pod short-lived, created when someone
  needs the screen and deleted after, as `task mcp:login` does.

## Use

As a native sidecar with app-template. A restartable init container stops with
the pod's main container, so a Job's pod still completes:

```yaml
controllers:
  login:
    initContainers:
      display:
        image:
          repository: ghcr.io/tturnerdev/browser-display
          tag: latest@sha256:<digest>
        restartPolicy: Always
        env:
          DISPLAY: ":99"
        securityContext:
          allowPrivilegeEscalation: false
          readOnlyRootFilesystem: true
          capabilities: { drop: ["ALL"] }
    containers:
      app:
        env:
          DISPLAY: ":99"
persistence:
  x11:
    type: emptyDir
    advancedMounts:
      login:
        display: [{ path: /tmp/.X11-unix }]
        app: [{ path: /tmp/.X11-unix }]
  tmp:
    type: emptyDir
    advancedMounts:
      login:
        display: [{ path: /tmp }]
```

To open the screen, run
`kubectl -n <ns> port-forward pod/<pod> 6080:6080`, then go to
<http://localhost:6080>. Under WSL the forwarded port also answers on
Windows' `localhost`. The page connects at once and scales the screen to fit
the tab. Its side menu has a clipboard box for pasting text into the screen.

## Build and updates

- **Build:** `.github/workflows/browser-display.yaml` builds the image on every
  push to main that touches this folder. It publishes
  `ghcr.io/tturnerdev/browser-display:latest` and a dated
  `YYYY.MM.DD-<sha>` tag.
- **Updates:** apps pin `latest@sha256:…`, which Renovate can follow:
  1. Renovate bumps the Debian base image digest here.
  2. Merging that rebuilds the image.
  3. Renovate then moves each app's digest.
