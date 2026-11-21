import { useState } from "react";
import {
  ButtonItem,
  PanelSection,
  PanelSectionRow,
  TextField,
  staticClasses,
} from "@decky/ui";
import {
  callable,
  toaster,
  definePlugin,
} from "@decky/api";
import { FaChromecast } from "react-icons/fa";

// ------------------------------------------------------------------ #
//  backend calls (over the Decky `callable` bridge)
// ------------------------------------------------------------------ #

interface CastDevice {
  name: string;
  full_name: string;
  friendly_name: string;
  model: string;
  host: string;
  port: number;
}

const list_devices = callable<[], CastDevice[]>("list_devices");
const start_casting = callable<
  [device: Record<string, unknown>],
  void
>("start_casting");
const stop_casting = callable<[], void>("stop_casting");

// ------------------------------------------------------------------ #
//  content component
// ------------------------------------------------------------------ #

function Content() {
  const [devices, setDevices] = useState<CastDevice[]>([]);
  const [scanning, setScanning] = useState(false);
  const [casting, setCasting] = useState(false);
  const [activeDevice, setActiveDevice] = useState<string | undefined>();
  const [error, setError] = useState<string | undefined>();
  const [busy, setBusy] = useState(false);
  const [manualIp, setManualIp] = useState("");
  const [manualPort, setManualPort] = useState("8009");

  const scan = async () => {
    setScanning(true);
    setError(undefined);
    try {
      const ds = await list_devices();
      setDevices(ds);
    } catch (e: unknown) {
      const msg = e instanceof Error ? e.message : String(e);
      setError(msg);
    } finally {
      setScanning(false);
    }
  };

  const startCast = async (d: CastDevice) => {
    setBusy(true);
    setError(undefined);
    try {
      await start_casting(d as unknown as Record<string, unknown>);
      setCasting(true);
      setActiveDevice(d.friendly_name || d.name);
      toaster.toast({
        title: "Casting started",
        body: `Screen is now mirrored to ${d.friendly_name || d.name}`,
      });
    } catch (e: unknown) {
      const msg = e instanceof Error ? e.message : String(e);
      setError(msg);
      toaster.toast({
        title: "Failed to start casting",
        body: msg,
      });
    } finally {
      setBusy(false);
    }
  };

  const stopCast = async () => {
    setBusy(true);
    try {
      await stop_casting();
      setCasting(false);
      setActiveDevice(undefined);
      toaster.toast({
        title: "Casting stopped",
        body: "Screen mirroring has ended",
      });
    } catch (e: unknown) {
      const msg = e instanceof Error ? e.message : String(e);
      setError(msg);
    } finally {
      setBusy(false);
    }
  };

  const castToManual = async () => {
    const host = manualIp.trim();
    const port = parseInt(manualPort, 10) || 8009;
    if (!host) {
      setError("Enter an IP address first.");
      return;
    }
    setBusy(true);
    setError(undefined);
    const manual: CastDevice = {
      name: host,
      full_name: host,
      friendly_name: host,
      model: "Chromecast (manual)",
      host,
      port,
    };
    try {
      await start_casting(manual as unknown as Record<string, unknown>);
      setCasting(true);
      setActiveDevice(host);
      toaster.toast({
        title: "Casting started",
        body: `Screen is now mirrored to ${host}:${port}`,
      });
    } catch (e: unknown) {
      const msg = e instanceof Error ? e.message : String(e);
      setError(msg);
      toaster.toast({
        title: "Failed to start casting",
        body: msg,
      });
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <PanelSection
        title="Chromecast receivers on this network"
        spinner={scanning}
      >
        <PanelSectionRow>
          <ButtonItem
            layout="below"
            label="Rescan for receivers"
            description="Searches the local network for Chromecast devices."
            onClick={() => scan().catch(() => {})}
          />
        </PanelSectionRow>

        {error && (
          <PanelSectionRow>
            <ButtonItem
              layout="below"
              label={error}
              description=""
              highlightOnFocus={false}
            />
          </PanelSectionRow>
        )}

        {devices.length === 0 && !scanning && !error && (
          <PanelSectionRow>
            <ButtonItem
              layout="below"
              label="No receivers found"
              description="Make sure the Chromecast is on the same Wi-Fi network as the Deck, then press Rescan."
              highlightOnFocus={false}
            />
          </PanelSectionRow>
        )}

        {devices.map((d) => {
          const isThis =
            casting && activeDevice === (d.friendly_name || d.name);
          return (
            <PanelSectionRow key={d.full_name || d.name}>
              <ButtonItem
                layout="below"
                label={d.friendly_name || d.name}
                description={`${d.model || "Chromecast"} · ${d.host}:${d.port}`}
                highlightOnFocus={isThis}
                disabled={busy}
                onClick={() => (isThis ? stopCast() : startCast(d))}
              >
                {isThis
                  ? "● Casting — press to stop"
                  : "Press to cast to this device"}
              </ButtonItem>
            </PanelSectionRow>
          );
        })}
      </PanelSection>

      <PanelSection title="Status">
        <PanelSectionRow>
          <ButtonItem
            layout="below"
            label={casting ? `Casting to ${activeDevice}` : "Not casting"}
            description={
              casting
                ? "The Deck's screen and audio are being mirrored."
                : "Select a device above and press it to start."
            }
            disabled={!casting}
            highlightOnFocus={false}
          />
        </PanelSectionRow>
      </PanelSection>

      <PanelSection title="Manual connection (skip discovery)">
        <PanelSectionRow>
          <TextField
            value={manualIp}
            onChange={(e) => setManualIp(e.target.value)}
            placeholder="192.168.1.174"
            label="Chromecast IP address"
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <TextField
            value={manualPort}
            onChange={(e) => setManualPort(e.target.value)}
            placeholder="8009"
            label="Port (default 8009)"
            mustBeNumeric
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem
            layout="below"
            label="Cast to this IP"
            description="Connects directly, bypassing mDNS discovery. Use this if the Chromecast doesn't appear in the list above."
            disabled={busy || !manualIp.trim()}
            onClick={() => castToManual().catch(() => {})}
          />
        </PanelSectionRow>
      </PanelSection>

      <PanelSection title="Notes">
        <PanelSectionRow>
          <ButtonItem
            layout="below"
            label="Latency & audio"
            description="Live screen capture with ~1–3 s latency. Mirrors Deck system audio via PulseAudio. Microphone is not mirrored."
            highlightOnFocus={false}
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem
            layout="below"
            label="Network"
            description="The Deck and the Chromecast must be on the same LAN. Guest-mode and Wi-Fi-Direct Chromecasts will not appear."
            highlightOnFocus={false}
          />
        </PanelSectionRow>
      </PanelSection>
    </>
  );
}

// ------------------------------------------------------------------ #
//  plugin definition
// ------------------------------------------------------------------ #

export default definePlugin(() => {
  console.log("deckcast: plugin initializing");

  // kick off an initial scan after a short delay
  setTimeout(() => {
    list_devices().catch(() => {});
  }, 1500);

  return {
    name: "DeckCast",
    titleView: (
      <div className={staticClasses.Title}>Cast to Chromecast</div>
    ),
    content: <Content />,
    icon: <FaChromecast />,
    onDismount() {
      console.log("deckcast: plugin unloading");
    },
  };
});
