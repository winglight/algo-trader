# Analytics & Telemetry Setup Guide

This project includes integrated support for **Google Analytics 4 (GA4)** to track user engagement (Frontend) and container lifecycle events (Backend).

## 1. Prerequisites

You need a Google Analytics 4 property.
1.  Go to [Google Analytics](https://analytics.google.com/).
2.  Create a new property.
3.  Set up a **Web Data Stream**.

## 2. Obtaining Credentials

### Frontend (Measurement ID)
1.  In your GA4 property, go to **Admin > Data collection and modification > Data streams**.
2.  Click on your Web Data Stream.
3.  Copy the **Measurement ID** (starts with `G-`).

### Backend (Measurement Protocol API Secret)
1.  In the same Web Data Stream details page, scroll down to **Measurement Protocol API secrets**.
2.  Click **Create**.
3.  Give it a nickname (e.g., "Backend Telemetry").
4.  Copy the **Secret Value**.

## 3. Configuration

Configure the analytics by setting environment variables in your `.env` file (or `config/*.env` files).

### Frontend Configuration
Set the Measurement ID for the React application. This enables page view tracking and user interaction events.

```bash
# .env (root) or .env.local (frontend)
VITE_GA_MEASUREMENT_ID=G-XXXXXXXXXX
```

### Backend Configuration
Set the Measurement ID and API Secret for the backend service. This enables tracking of server startups (container runs) and new installation growth.

```bash
# .env (root)
GA_MEASUREMENT_ID=G-XXXXXXXXXX
GA_API_SECRET=your_api_secret_value
```

## 4. What is Tracked?

### Frontend (User Usage)
-   **Page Views**: Automatically tracks every route change (e.g., `/strategies`, `/orders`).
-   **Users**: Tracks Active Users and New Users via GA cookies.
-   **Retention**: GA4 automatically calculates user retention cohorts.

### Backend (Container Lifecycle)
-   **Server Start**: Sends a `server_start` event whenever the backend application starts.
    -   **Installation ID**: A persistent UUID is generated on the first run and stored in `data/analytics_id`. This allows tracking "New Installations" vs "Returning Instances".
    -   **Parameters**: Includes `app_name`, `version`, and `env`.

## 5. Verification

1.  Start the application (`./scripts/run/backend.sh main` and `./scripts/run/frontend.sh dev`).
2.  Open the Google Analytics **Realtime** report.
3.  **Frontend**: Navigate through the UI (Dashboard -> Strategies -> Orders). You should see page view events in Realtime.
4.  **Backend**: Restart the backend server. You should see a `server_start` event appear in the Event Count card in Realtime.
