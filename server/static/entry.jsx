/* Build entry — bundles the front-end into one script.
   React/ReactDOM are window globals from the vendored UMD builds loaded before
   this bundle (see templates/call.html); they are not imported here. Importing
   app.jsx pulls in the whole component graph. */
import './app.jsx';
