import { mount } from "svelte";
import App from "./App.svelte";
import "./theme.css";
import "./base.css";
import "./layout.css";
import "./components.css";
mount(App, { target: document.getElementById("app")! });
