import type { SwitchConflictInfo } from "../../state/CartContext";
import { Button } from "../ui/Button";
import { Dialog } from "../ui/Dialog";

export interface SwitchRestaurantDialogProps {
  conflict: SwitchConflictInfo | null;
  busy: boolean;
  driftWarning: string | null;
  onKeepCurrent: () => void;
  onConfirmSwitch: () => void;
}

/**
 * Accessible native confirmation dialog for single-restaurant basket switching.
 * Never clears the existing basket without explicit customer confirmation.
 */
export function SwitchRestaurantDialog({
  conflict,
  busy,
  driftWarning,
  onKeepCurrent,
  onConfirmSwitch,
}: SwitchRestaurantDialogProps) {
  return (
    <Dialog
      open={conflict !== null}
      onClose={onKeepCurrent}
      title="Replace your basket?"
      footer={
        <>
          <Button variant="quiet" onClick={onKeepCurrent} disabled={busy}>
            Keep current basket
          </Button>
          <Button variant="primary" onClick={onConfirmSwitch} loading={busy}>
            Switch restaurant
          </Button>
        </>
      }
    >
      {conflict && (
        <div className="tg-switch-copy">
          <p>
            Your basket currently contains dishes from{" "}
            <strong>{conflict.currentRestaurantName}</strong>. Adding{" "}
            <strong>{conflict.dishName}</strong> from{" "}
            <strong>{conflict.requestedRestaurantName}</strong> will replace your current basket.
          </p>
          <p className="tg-hint" style={{ margin: "8px 0 0" }}>
            Orders come from one kitchen at a time so preparation and delivery estimates stay accurate.
          </p>
          {driftWarning && (
            <div className="tg-callout tg-callout-warn" role="alert" style={{ marginTop: "12px", marginBottom: 0 }}>
              {driftWarning}
            </div>
          )}
        </div>
      )}
    </Dialog>
  );
}
