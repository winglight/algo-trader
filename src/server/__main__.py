"""Run the container's trading API gateway."""

import uvicorn


if __name__ == "__main__":
    uvicorn.run(
        "src.server.application:create_app",
        factory=True,
        host="0.0.0.0",
        port=8000,
        # The managed client already checks JSON ping/pong end to end. The
        # legacy transport can time out first when control replies are delayed
        # by a full receive queue or the reverse-proxy path.
        ws_ping_interval=None,
    )
