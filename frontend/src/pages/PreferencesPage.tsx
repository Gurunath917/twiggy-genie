import { useNavigate } from "react-router-dom";
import { useAuth } from "../state/AuthContext";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { useToast } from "../state/ToastContext";
import { DIET_LABEL } from "../utils/constants";
import { formatRupees } from "../utils/format";
import { PreferencesForm } from "../components/profile/PreferencesForm";
import { Badge } from "../components/ui/Badge";
import { Spinner } from "../components/ui/Feedback";
import { Container, PageHeading } from "../components/ui/Layout";

export function PreferencesPage() {
  useDocumentTitle("Dining preferences | Twiggy Genie");
  const { user, updateProfile } = useAuth();
  const { notify } = useToast();
  const navigate = useNavigate();

  if (!user) {
    return (
      <Container className="tg-page">
        <Spinner label="Loading your preferences..." />
      </Container>
    );
  }

  return (
    <Container className="tg-page">
      <PageHeading
        title="Dining preferences"
        description="Personalize your delivery location, food preferences, allergies to avoid, and preferred budget."
      />

      <div className="tg-prefs-layout">
        <div className="tg-surface-card">
          <PreferencesForm
            key={`${user.id}-${user.profile.diet}-${user.profile.city}-${user.profile.budget ?? "none"}-${user.profile.allergens.join(",")}-${user.profile.lat ?? "x"}-${user.profile.lng ?? "x"}`}
            profile={user.profile}
            onSave={async (payload) => {
              await updateProfile(payload);
              notify("Preferences saved.", "safe");
              navigate("/", { replace: true });
            }}
          />
        </div>

        <aside className="tg-surface-card" aria-label="My profile summary">
          <h2 style={{ fontFamily: "var(--font-display)", fontSize: "1.2rem", margin: "0 0 14px" }}>
            My profile
          </h2>
          <dl style={{ margin: 0, display: "flex", flexDirection: "column", gap: "12px", fontSize: "0.9rem" }}>
            <div>
              <dt className="tg-hint">Username</dt>
              <dd style={{ margin: "2px 0 0", fontWeight: 600 }}>{user.username}</dd>
            </div>
            <div>
              <dt className="tg-hint">City</dt>
              <dd style={{ margin: "2px 0 0", fontWeight: 600 }}>{user.profile.city}</dd>
            </div>
            <div>
              <dt className="tg-hint">Food preference</dt>
              <dd style={{ margin: "4px 0 0" }}>
                <Badge tone="safe">{DIET_LABEL[user.profile.diet]}</Badge>
              </dd>
            </div>
            <div>
              <dt className="tg-hint">Allergies to avoid</dt>
              <dd style={{ margin: "4px 0 0", display: "flex", flexWrap: "wrap", gap: "6px" }}>
                {user.profile.allergens.length > 0 ? (
                  user.profile.allergens.map((a) => (
                    <Badge key={a} tone="warn">
                      {a.replace("_", " ")}
                    </Badge>
                  ))
                ) : (
                  <span style={{ color: "var(--color-muted)" }}>None selected</span>
                )}
              </dd>
            </div>
            <div>
              <dt className="tg-hint">Preferred budget</dt>
              <dd className="num" style={{ margin: "2px 0 0", fontWeight: 600 }}>
                {user.profile.budget !== null ? formatRupees(user.profile.budget) : "Flexible"}
              </dd>
            </div>
            <div>
              <dt className="tg-hint">Delivery location</dt>
              <dd style={{ margin: "2px 0 0", color: "var(--color-muted)" }}>
                {user.profile.lat !== null && user.profile.lng !== null
                  ? `${user.profile.lat}, ${user.profile.lng}`
                  : "Estimated from your city centre"}
              </dd>
            </div>
          </dl>
        </aside>
      </div>
    </Container>
  );
}
