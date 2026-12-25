import { BrowserRouter, Route, Routes } from "react-router-dom";
import { AppShell } from "./components/layout/AppShell";
import { ErrorBoundary } from "./components/layout/ErrorBoundary";
import { ProtectedRoute } from "./components/layout/ProtectedRoute";
import { HomePage } from "./pages/HomePage";
import { LoginPage } from "./pages/LoginPage";
import { MilestonePlaceholder } from "./pages/MilestonePlaceholder";
import { NotFoundPage } from "./pages/NotFoundPage";
import { PreferencesPage } from "./pages/PreferencesPage";
import { RegisterPage } from "./pages/RegisterPage";
import { AuthProvider } from "./state/AuthContext";
import { ToastProvider } from "./state/ToastContext";

export function AppRoutes() {
  return (
    <Routes>
      <Route element={<AppShell />}>
        <Route index element={<HomePage />} />
        <Route path="/login" element={<LoginPage />} />
        <Route path="/register" element={<RegisterPage />} />
        <Route
          path="/preferences"
          element={
            <ProtectedRoute>
              <PreferencesPage />
            </ProtectedRoute>
          }
        />
        <Route
          path="/restaurants"
          element={
            <MilestonePlaceholder
              title="Discover kitchens"
              description="Open kitchens across your city with dietary and allergen screening."
              milestone="M7.2"
            />
          }
        />
        <Route
          path="/restaurants/:id"
          element={
            <MilestonePlaceholder
              title="Kitchen menu"
              description="Filtered dishes matched deterministically to your dining profile."
              milestone="M7.2"
            />
          }
        />
        <Route
          path="/basket"
          element={
            <ProtectedRoute>
              <MilestonePlaceholder
                title="Your basket"
                description="Review selected dishes, budget alerts, and restaurant switching confirmation."
                milestone="M7.3"
              />
            </ProtectedRoute>
          }
        />
        <Route
          path="/orders/confirm/:confirmationId"
          element={
            <ProtectedRoute>
              <MilestonePlaceholder
                title="Order review & approval"
                description="Dedicated approval step for reviewing exact order totals before placement."
                milestone="M7.3"
              />
            </ProtectedRoute>
          }
        />
        <Route
          path="/orders"
          element={
            <ProtectedRoute>
              <MilestonePlaceholder
                title="Your orders"
                description="Persisted order history and status timelines."
                milestone="M7.3"
              />
            </ProtectedRoute>
          }
        />
        <Route
          path="/orders/:id"
          element={
            <ProtectedRoute>
              <MilestonePlaceholder
                title="Order details"
                description="Order status timeline and eligible cancellation."
                milestone="M7.3"
              />
            </ProtectedRoute>
          }
        />
        <Route
          path="/genie"
          element={
            <MilestonePlaceholder
              title="Genie Concierge"
              description="Dedicated conversational meal discovery and ordering workspace."
              milestone="M7.4"
            />
          }
        />
        <Route path="*" element={<NotFoundPage />} />
      </Route>
    </Routes>
  );
}

export function App() {
  return (
    <ErrorBoundary>
      <ToastProvider>
        <AuthProvider>
          <BrowserRouter>
            <AppRoutes />
          </BrowserRouter>
        </AuthProvider>
      </ToastProvider>
    </ErrorBoundary>
  );
}

export default App;
