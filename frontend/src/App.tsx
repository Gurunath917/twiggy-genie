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
import { RestaurantMenuPage } from "./pages/RestaurantMenuPage";
import { RestaurantsPage } from "./pages/RestaurantsPage";
import { AuthProvider } from "./state/AuthContext";
import { ToastProvider } from "./state/ToastContext";

export function AppRoutes() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route path="/register" element={<RegisterPage />} />
      <Route element={<AppShell />}>
        <Route index element={<HomePage />} />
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
            <ProtectedRoute>
              <RestaurantsPage />
            </ProtectedRoute>
          }
        />
        <Route
          path="/restaurants/:id"
          element={
            <ProtectedRoute>
              <RestaurantMenuPage />
            </ProtectedRoute>
          }
        />
        <Route
          path="/basket"
          element={
            <ProtectedRoute>
              <MilestonePlaceholder
                title="Your basket"
                description="Review selected dishes, budget notices, and kitchen switching confirmation."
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
                description="Saved order history and status timelines."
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
